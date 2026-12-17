package org.botheart.companion

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.IBinder
import android.os.PowerManager
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.util.Log
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.KeywordSpotter
import com.k2fsa.sherpa.onnx.KeywordSpotterConfig
import com.k2fsa.sherpa.onnx.OnlineModelConfig
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.OnlineTransducerModelConfig
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

/**
 * 纯离线本地中文唤醒词服务（默认唤醒词：「小心小心」）。
 *
 * 隐私与续航约束：
 * 1. 基于 Sherpa-ONNX WenetSpeech 3.3M int8 模型 100% 在本机 CPU 推理，绝不上传任何环境音频。
 * 2. 仅亮屏监听：监听 ACTION_SCREEN_OFF / ACTION_SCREEN_ON，息屏立刻释放 AudioRecord 省电。
 * 3. 麦克风礼让：助理浮层收音或通话期间自动暂停并释放 AudioRecord，不抢占系统语音识别或微信语音。
 */
class WakeWordService : Service() {
    companion object {
        const val WAKE_WORD_LABEL = "小心小心"
        private const val TAG = "BotHeartWake"
        private const val PREFS = "heart_assistant_prefs"
        private const val KEY_ENABLED = "wake_word_enabled"
        private const val CHANNEL_ID = "botheart_wake_word"
        private const val NOTIFICATION_ID = 4208
        private const val SAMPLE_RATE = 16000
        private const val COOLDOWN_MS = 2800L

        private val running = AtomicBoolean(false)
        private val micYielded = AtomicBoolean(false)
        private val lastTriggerMs = AtomicLong(0L)

        @JvmStatic
        fun isEnabled(context: Context): Boolean =
            context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .getBoolean(KEY_ENABLED, false)

        @JvmStatic
        fun isLive(): Boolean = running.get()

        @JvmStatic
        fun setMicYielded(yielded: Boolean) {
            micYielded.set(yielded)
        }

        @JvmStatic
        fun setEnabled(context: Context, enable: Boolean): Boolean {
            val app = context.applicationContext
            app.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
                .putBoolean(KEY_ENABLED, enable).apply()
            return if (enable) startIfReady(app) else {
                stop(app)
                true
            }
        }

        @JvmStatic
        fun startIfReady(context: Context): Boolean {
            val app = context.applicationContext
            if (!isEnabled(app)) return false
            if (app.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                return false
            }
            return try {
                app.startForegroundService(Intent(app, WakeWordService::class.java))
                true
            } catch (e: Exception) {
                Log.w(TAG, "Failed to start WakeWordService: ${e.message}")
                false
            }
        }

        @JvmStatic
        fun stop(context: Context) {
            val app = context.applicationContext
            try {
                app.stopService(Intent(app, WakeWordService::class.java))
            } catch (_: Exception) {
            }
        }
    }

    private val screenOn = AtomicBoolean(true)
    private val stopRequested = AtomicBoolean(false)
    private var workerThread: Thread? = null
    private var spotter: KeywordSpotter? = null

    private val screenReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            when (intent?.action) {
                Intent.ACTION_SCREEN_OFF -> screenOn.set(false)
                Intent.ACTION_SCREEN_ON, Intent.ACTION_USER_PRESENT -> screenOn.set(true)
            }
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        val pm = getSystemService(PowerManager::class.java)
        screenOn.set(pm?.isInteractive != false)
        val filter = IntentFilter().apply {
            addAction(Intent.ACTION_SCREEN_OFF)
            addAction(Intent.ACTION_SCREEN_ON)
            addAction(Intent.ACTION_USER_PRESENT)
        }
        registerReceiver(screenReceiver, filter, RECEIVER_NOT_EXPORTED)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!isEnabled(this) || checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            stopSelf()
            return START_NOT_STICKY
        }
        ensureNotificationChannel()
        try {
            startForeground(
                NOTIFICATION_ID,
                buildNotification("正在离线监听「$WAKE_WORD_LABEL」（仅亮屏 · 不上传音频）"),
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
            )
        } catch (e: Exception) {
            Log.w(TAG, "startForeground microphone failed: ${e.message}")
            stopSelf()
            return START_NOT_STICKY
        }

        if (running.compareAndSet(false, true)) {
            stopRequested.set(false)
            workerThread = Thread(::listenLoop, "heart-wake-word").apply {
                isDaemon = true
                start()
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        stopRequested.set(true)
        running.set(false)
        workerThread?.interrupt()
        workerThread = null
        try {
            unregisterReceiver(screenReceiver)
        } catch (_: Exception) {
        }
        releaseSpotter()
        super.onDestroy()
    }

    private fun initSpotter(): KeywordSpotter? {
        spotter?.let { return it }
        return try {
            val config = KeywordSpotterConfig(
                featConfig = FeatureConfig(sampleRate = SAMPLE_RATE, featureDim = 80),
                modelConfig = OnlineModelConfig(
                    transducer = OnlineTransducerModelConfig(
                        encoder = "kws/encoder.int8.onnx",
                        decoder = "kws/decoder.int8.onnx",
                        joiner = "kws/joiner.int8.onnx",
                    ),
                    tokens = "kws/tokens.txt",
                    numThreads = 2,
                    provider = "cpu",
                    modelType = "zipformer2",
                ),
                maxActivePaths = 4,
                keywordsFile = "kws/keywords.txt",
                keywordsScore = 1.5f,
                keywordsThreshold = 0.25f,
                numTrailingBlanks = 1,
            )
            KeywordSpotter(assets, config).also {
                spotter = it
                Log.i(TAG, "Sherpa-ONNX KWS ready for 「$WAKE_WORD_LABEL」")
            }
        } catch (t: Throwable) {
            Log.e(TAG, "Init KeywordSpotter failed: ${t.message}", t)
            null
        }
    }

    private fun releaseSpotter() {
        try {
            spotter?.release()
        } catch (_: Throwable) {
        }
        spotter = null
    }

    private fun shouldCaptureAudio(): Boolean {
        if (stopRequested.get() || !isEnabled(this)) return false
        if (!screenOn.get() || micYielded.get()) return false
        val am = getSystemService(AudioManager::class.java)
        val mode = am?.mode ?: AudioManager.MODE_NORMAL
        if (mode == AudioManager.MODE_IN_CALL || mode == AudioManager.MODE_IN_COMMUNICATION || mode == AudioManager.MODE_RINGTONE) {
            return false
        }
        return true
    }

    private fun listenLoop() {
        val kws = initSpotter()
        if (kws == null) {
            running.set(false)
            stopSelf()
            return
        }
        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(3200)
        val chunkSamples = 1600 // 100ms at 16kHz
        val pcmBuffer = ShortArray(chunkSamples)
        val floatBuffer = FloatArray(chunkSamples)

        while (!stopRequested.get()) {
            if (!shouldCaptureAudio()) {
                try {
                    Thread.sleep(250L)
                } catch (_: InterruptedException) {
                    break
                }
                continue
            }

            var recorder: AudioRecord? = null
            var stream: OnlineStream? = null
            try {
                if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                    break
                }
                recorder = AudioRecord(
                    MediaRecorder.AudioSource.VOICE_RECOGNITION,
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    minBuf * 2,
                )
                if (recorder.state != AudioRecord.STATE_INITIALIZED) {
                    Log.w(TAG, "AudioRecord not initialized, retrying shortly")
                    recorder.release()
                    Thread.sleep(600L)
                    continue
                }
                stream = kws.createStream("")
                recorder.startRecording()

                while (shouldCaptureAudio()) {
                    val read = recorder.read(pcmBuffer, 0, pcmBuffer.size)
                    if (read <= 0) {
                        if (read < 0) break
                        continue
                    }
                    val samples = if (read == floatBuffer.size) floatBuffer else FloatArray(read)
                    for (i in 0 until read) {
                        samples[i] = pcmBuffer[i] / 32768.0f
                    }
                    stream.acceptWaveform(samples, SAMPLE_RATE)
                    while (kws.isReady(stream)) {
                        kws.decode(stream)
                    }
                    val res = kws.getResult(stream)
                    if (res.keyword.isNotBlank()) {
                        kws.reset(stream)
                        val now = System.currentTimeMillis()
                        if (now - lastTriggerMs.get() >= COOLDOWN_MS) {
                            lastTriggerMs.set(now)
                            Log.i(TAG, "Wake word detected: ${res.keyword}")
                            // 立刻礼让麦克风，避免与随后弹出的语音识别浮层抢麦
                            micYielded.set(true)
                            onWakeWordTriggered()
                            break
                        }
                    }
                }
            } catch (_: InterruptedException) {
                break
            } catch (t: Throwable) {
                Log.w(TAG, "Wake loop error: ${t.message}")
                try {
                    Thread.sleep(500L)
                } catch (_: InterruptedException) {
                    break
                }
            } finally {
                try {
                    recorder?.stop()
                } catch (_: Exception) {
                }
                try {
                    recorder?.release()
                } catch (_: Exception) {
                }
                try {
                    stream?.release()
                } catch (_: Exception) {
                }
            }
        }
        running.set(false)
    }

    private fun onWakeWordTriggered() {
        try {
            val vm = getSystemService(VibratorManager::class.java)
            val vibrator: Vibrator? = vm?.defaultVibrator
            vibrator?.vibrate(VibrationEffect.createOneShot(45L, VibrationEffect.DEFAULT_AMPLITUDE))
        } catch (_: Exception) {
        }
        try {
            val launch = Intent(this, HeartAssistantActivity::class.java).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            }
            startActivity(launch)
        } catch (e: Exception) {
            Log.w(TAG, "Failed to launch HeartAssistantActivity on wake: ${e.message}")
            micYielded.set(false)
        }
    }

    private fun ensureNotificationChannel() {
        val nm = getSystemService(NotificationManager::class.java) ?: return
        val existing = nm.getNotificationChannel(CHANNEL_ID)
        if (existing != null) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            "离线语音唤醒（小心小心）",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "仅亮屏时在本机离线监听唤醒词「小心小心」，不上传环境音频。"
            setShowBadge(false)
        }
        nm.createNotificationChannel(channel)
    }

    private fun buildNotification(text: String): Notification {
        val openIntent = Intent(this, HeartAssistantActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        }
        val pi = PendingIntent.getActivity(
            this, 4208, openIntent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return Notification.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.heartbeat)
            .setContentTitle("心 · 语音唤醒已就绪")
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(pi)
            .build()
    }
}
