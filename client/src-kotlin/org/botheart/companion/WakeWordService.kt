package org.botheart.companion

import android.Manifest
import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.content.res.Configuration
import android.hardware.display.DisplayManager
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.BatteryManager
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.util.Log
import android.view.Display
import android.view.Surface
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.KeywordSpotter
import com.k2fsa.sherpa.onnx.KeywordSpotterConfig
import com.k2fsa.sherpa.onnx.OnlineModelConfig
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.OnlineTransducerModelConfig
import java.util.ArrayDeque
import java.util.ArrayList
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

/**
 * 纯离线本地中文唤醒词服务（默认唤醒词：「小心小心」 · v2）：
 * 1. KWS numThreads=1 降低后台常驻 CPU/功耗；ASR 改为按需懒加载 + 5 分钟空闲释放。
 * 2. 支持可配置音源（MIC / VOICE_RECOGNITION A/B）+ 硬件 AGC/降噪。
 * 3. 维护 1.2s 滚动环形音频缓冲，命中 KWS 后调用已驻留 ASR 执行二级复核，静默过滤电视/背景人声误触。
 * 4. 播报期间支持语音打断（barge-in）：切换 VOICE_COMMUNICATION + 硬件 AEC（或耳机态）监听唤醒词，命中即刻停播转聆听。
 * 5. 可选「充电时息屏监听」：仅在插电充电且息屏时保持唤醒，锁屏态仍严格禁止控机。
 */
class WakeWordService : Service() {
    companion object {
        const val WAKE_WORD_LABEL = "小心小心"
        const val SENSITIVITY_HIGH = "high"
        const val SENSITIVITY_MEDIUM = "medium"
        const val SENSITIVITY_LOW = "low"

        private const val TAG = "BotHeartWake"
        private const val PREFS = "heart_assistant_prefs"
        private const val KEY_ENABLED = "wake_word_enabled"
        private const val KEY_SENSITIVITY = "wake_word_sensitivity"
        private const val LEGACY_NOTIFICATION_ID = 4208
        private const val WAKE_FALLBACK_NOTIFICATION_ID = 4209
        private const val SAMPLE_RATE = 16000
        private const val COOLDOWN_MS = 2600L

        private const val ACTION_RELOAD = "org.botheart.companion.WAKE_RELOAD"
        private const val ONE_SHOT_TTL_MS = 2200L
        private const val MIC_YIELD_SELF_HEAL_MS = 1500L
        private const val LAUNCH_VERIFY_DELAY_MS = 650L
        private const val PRE_ROLL_CHUNKS = 20 // ~1.2s rolling window for secondary ASR verification

        private data class OneShotChunk(val samples: FloatArray, val capturedAtMs: Long)

        private val mainHandler = Handler(Looper.getMainLooper())
        private val running = AtomicBoolean(false)
        private val workerSeq = AtomicLong(0L)
        private val micYielded = AtomicBoolean(false)
        private val micYieldedAtMs = AtomicLong(0L)
        private val micActive = AtomicBoolean(false)
        private val micLock = Object()
        private val lastTriggerMs = AtomicLong(0L)
        private val lastWakeElapsedMs = AtomicLong(0L)
        private val bargeInCallbackRef = AtomicReference<Runnable?>(null)
        private val oneShotBuffer = ConcurrentLinkedQueue<OneShotChunk>()
        private const val MAX_ONE_SHOT_CHUNKS = 24 // ~1.44s bridge across Activity startup

        @JvmStatic
        fun clearOneShotAudio() {
            oneShotBuffer.clear()
        }

        @JvmStatic
        fun drainOneShotAudio(): List<FloatArray> {
            val now = SystemClock.elapsedRealtime()
            val out = ArrayList<FloatArray>()
            while (true) {
                val chunk = oneShotBuffer.poll() ?: break
                if (now - chunk.capturedAtMs <= ONE_SHOT_TTL_MS) {
                    out.add(chunk.samples)
                }
            }
            return out
        }

        /** 由 AssistantOverlayView.onSessionShown 消费唤醒→浮层首显延迟（毫秒），未命中返回 -1。 */
        @JvmStatic
        fun consumeWakeOverlayLatencyMs(): Long {
            val t = lastWakeElapsedMs.getAndSet(0L)
            if (t <= 0L) return -1L
            val diff = SystemClock.elapsedRealtime() - t
            return if (diff in 0L..10_000L) diff else -1L
        }

        /**
         * 播报期间注册语音打断回调：仅在开启打断开关、且具备硬件回声消除或已连耳机时激活。
         * 传入 null 退出打断监听。
         */
        @JvmStatic
        fun setBargeInCallback(context: Context?, callback: Runnable?) {
            if (callback == null) {
                bargeInCallbackRef.set(null)
                return
            }
            if (context == null || !AssistantStatusHelper.isBargeInEnabled(context) || !running.get()) {
                bargeInCallbackRef.set(null)
                return
            }
            if (!canSafelyBargeIn(context)) {
                bargeInCallbackRef.set(null)
                return
            }
            bargeInCallbackRef.set(callback)
            setMicYielded(false)
        }

        private fun canSafelyBargeIn(context: Context): Boolean {
            if (AcousticEchoCanceler.isAvailable()) return true
            val am = context.applicationContext.getSystemService(AudioManager::class.java) ?: return false
            return try {
                am.getDevices(AudioManager.GET_DEVICES_OUTPUTS).any { d ->
                    d.type == AudioDeviceInfo.TYPE_WIRED_HEADSET
                        || d.type == AudioDeviceInfo.TYPE_WIRED_HEADPHONES
                        || d.type == AudioDeviceInfo.TYPE_USB_HEADSET
                        || d.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP
                        || d.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO
                        || d.type == AudioDeviceInfo.TYPE_BLE_HEADSET
                }
            } catch (_: Throwable) {
                false
            }
        }

        @JvmStatic
        fun isEnabled(context: Context): Boolean =
            context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .getBoolean(KEY_ENABLED, false)

        @JvmStatic
        fun getSensitivity(context: Context): String =
            context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .getString(KEY_SENSITIVITY, SENSITIVITY_HIGH) ?: SENSITIVITY_HIGH

        @JvmStatic
        fun sensitivityLabel(value: String): String = when (value) {
            SENSITIVITY_LOW -> "低（更防误触）"
            SENSITIVITY_MEDIUM -> "中（均衡）"
            else -> "高（推荐 · 轻声易唤醒）"
        }

        @JvmStatic
        fun reloadIfRunning(context: Context) {
            val app = context.applicationContext
            if (!isEnabled(app)) return
            try {
                val reload = Intent(app, WakeWordService::class.java).setAction(ACTION_RELOAD)
                app.startForegroundService(reload)
            } catch (_: Exception) {
                startIfReady(app)
            }
        }

        @JvmStatic
        fun cycleSensitivity(context: Context): String {
            val next = when (getSensitivity(context)) {
                SENSITIVITY_HIGH -> SENSITIVITY_MEDIUM
                SENSITIVITY_MEDIUM -> SENSITIVITY_LOW
                else -> SENSITIVITY_HIGH
            }
            val app = context.applicationContext
            app.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
                .putString(KEY_SENSITIVITY, next).apply()
            reloadIfRunning(app)
            return next
        }

        @JvmStatic
        fun refreshStandaloneNotification(context: Context) {
            if (!running.get()) return
            try {
                val app = context.applicationContext
                FocusService.channels(app)
                val nm = app.getSystemService(NotificationManager::class.java) ?: return
                nm.notify(FocusService.RUNNING_ID, buildStandaloneNotification(app))
            } catch (_: Exception) {
            }
        }

        private fun buildStandaloneNotification(context: Context): Notification {
            val openIntent = Intent(context, HeartAssistantActivity::class.java).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            }
            val pi = PendingIntent.getActivity(
                context, 4208, openIntent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            return Notification.Builder(context, FocusService.MONITOR)
                .setSmallIcon(R.drawable.heartbeat)
                .setContentTitle("BotHeart · 语音唤醒运行中")
                .setContentText("亮屏喊「$WAKE_WORD_LABEL」（纯离线 · 不上传音频）")
                .setOngoing(true)
                .setContentIntent(pi)
                .build()
        }

        @JvmStatic
        fun isLive(): Boolean = running.get()

        @JvmStatic
        fun setMicYielded(yielded: Boolean) {
            micYielded.set(yielded)
            micYieldedAtMs.set(if (yielded) SystemClock.elapsedRealtime() else 0L)
        }

        @JvmStatic
        fun cancelWakeFallbackNotification(context: Context) {
            runCatching {
                context.applicationContext.getSystemService(NotificationManager::class.java)
                    ?.cancel(WAKE_FALLBACK_NOTIFICATION_ID)
            }
        }

        @JvmStatic
        fun waitUntilMicReleased(timeoutMs: Long) {
            if (!micActive.get()) return
            val deadline = System.currentTimeMillis() + timeoutMs
            synchronized(micLock) {
                while (micActive.get()) {
                    val left = deadline - System.currentTimeMillis()
                    if (left <= 0L) break
                    try {
                        micLock.wait(left)
                    } catch (_: InterruptedException) {
                        break
                    }
                }
            }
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
    private val reloadRequested = AtomicBoolean(false)
    @Volatile
    private var workerThread: Thread? = null
    private var cachedInCall = false
    private var cachedLandscape = false
    private var cachedCharging = false
    private var lastModeCheckMs = 0L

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
        // P1-11：不在 WakeWordService 冷启时预热 26MB ASR 模型，改为首次唤起懒加载 + 5 分钟空闲释放
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!isEnabled(this) || checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            stopSelf()
            return START_NOT_STICKY
        }
        FocusService.channels(this)
        // 清理旧版独立通知槽 4208，与 FocusService 共用 RUNNING_ID=1 合并为单一后台横幅
        runCatching { getSystemService(NotificationManager::class.java)?.cancel(LEGACY_NOTIFICATION_ID) }
        try {
            val merged = FocusService.buildMergedNotificationForWake() ?: buildStandaloneNotification(this)
            startForeground(
                FocusService.RUNNING_ID,
                merged,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
            )
        } catch (e: Exception) {
            Log.w(TAG, "startForeground microphone failed: ${e.message}")
            stopSelf()
            return START_NOT_STICKY
        }

        if (intent?.action == ACTION_RELOAD) {
            reloadRequested.set(true)
        }
        val prevThread = workerThread
        if (prevThread == null || !prevThread.isAlive) {
            stopRequested.set(false)
            running.set(true)
            val mySeq = workerSeq.incrementAndGet()
            workerThread = Thread({ listenLoop(mySeq) }, "heart-wake-word").apply {
                isDaemon = true
                start()
            }
        }
        FocusService.refreshSharedNotification()
        return START_STICKY
    }

    override fun onDestroy() {
        stopRequested.set(true)
        running.set(false)
        bargeInCallbackRef.set(null)
        clearOneShotAudio()
        workerThread?.interrupt()
        workerThread = null
        try {
            unregisterReceiver(screenReceiver)
        } catch (_: Exception) {
        }
        if (FocusService.isLive()) {
            stopForeground(STOP_FOREGROUND_DETACH)
            FocusService.refreshSharedNotification()
        } else {
            stopForeground(STOP_FOREGROUND_REMOVE)
        }
        // P0-7：绝不在主线程直接释放原生 KeywordSpotter，由 listenLoop 后台线程在最外层 finally 独占释放
        super.onDestroy()
    }

    private fun createSpotter(): KeywordSpotter? {
        val (score, threshold) = when (getSensitivity(this)) {
            SENSITIVITY_LOW -> 1.4f to 0.30f
            SENSITIVITY_MEDIUM -> 1.7f to 0.22f
            else -> 2.0f to 0.16f
        }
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
                    numThreads = 1,
                    provider = "cpu",
                    modelType = "zipformer2",
                ),
                maxActivePaths = 4,
                keywordsFile = "kws/keywords.txt",
                keywordsScore = score,
                keywordsThreshold = threshold,
                numTrailingBlanks = 1,
            )
            KeywordSpotter(assets, config).also {
                Log.i(TAG, "Sherpa-ONNX KWS ready for 「$WAKE_WORD_LABEL」 (score=$score, threshold=$threshold, threads=1)")
            }
        } catch (t: Throwable) {
            Log.e(TAG, "Init KeywordSpotter failed: ${t.message}", t)
            null
        }
    }

    private fun isDevicePluggedIn(): Boolean {
        return try {
            val battery = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            val plugged = battery?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0
            plugged != 0
        } catch (_: Throwable) {
            false
        }
    }

    private fun shouldCaptureAudio(): Boolean {
        if (stopRequested.get() || reloadRequested.get() || !isEnabled(this)) return false
        val now = System.currentTimeMillis()
        if (now - lastModeCheckMs >= 1000L) {
            lastModeCheckMs = now
            // 定期同步硬件亮屏状态，防止系统广播延迟或丢包导致唤醒词永久休眠
            val pm = getSystemService(PowerManager::class.java)
            if (pm != null) {
                screenOn.set(pm.isInteractive)
            }
            if (!screenOn.get() && AssistantStatusHelper.isChargingScreenOffWakeEnabled(this)) {
                cachedCharging = isDevicePluggedIn()
            } else {
                cachedCharging = false
            }
            // 自愈残留 micYielded 死锁：浮层与本机 ASR 均不活跃超过 1.5s 自动收回麦克风监听
            if (micYielded.get()
                && !AssistantOverlayView.isAnySessionVisible()
                && !LocalStreamingAsr.isRunning()
            ) {
                val yieldedAt = micYieldedAtMs.get()
                if (yieldedAt > 0L && SystemClock.elapsedRealtime() - yieldedAt >= MIC_YIELD_SELF_HEAL_MS) {
                    Log.w(TAG, "Auto-healing stale micYielded flag")
                    setMicYielded(false)
                }
            }
            val am = getSystemService(AudioManager::class.java)
            val mode = am?.mode ?: AudioManager.MODE_NORMAL
            cachedInCall = (mode == AudioManager.MODE_IN_CALL
                    || mode == AudioManager.MODE_IN_COMMUNICATION
                    || mode == AudioManager.MODE_RINGTONE)
            var isLand = resources.configuration.orientation == Configuration.ORIENTATION_LANDSCAPE
            if (!isLand) {
                val dm = getSystemService(DisplayManager::class.java)
                val rot = dm?.getDisplay(Display.DEFAULT_DISPLAY)?.rotation ?: Surface.ROTATION_0
                isLand = (rot == Surface.ROTATION_90 || rot == Surface.ROTATION_270)
            }
            cachedLandscape = isLand
        }
        val allowScreen = screenOn.get() || (AssistantStatusHelper.isChargingScreenOffWakeEnabled(this) && cachedCharging)
        if (!allowScreen || micYielded.get()) return false
        return !cachedInCall && !cachedLandscape
    }

    private fun markMicReleased() {
        micActive.set(false)
        synchronized(micLock) {
            micLock.notifyAll()
        }
    }

    private fun listenLoop(mySeq: Long) {
        var kws: KeywordSpotter? = null
        try {
            kws = createSpotter()
            if (kws == null) {
                stopSelf()
                return
            }
            val minBuf = AudioRecord.getMinBufferSize(
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            ).coerceAtLeast(3200)
            val chunkSamples = 960 // 60ms chunks for faster mic release handoff
            val pcmBuffer = ShortArray(chunkSamples)
            val floatBuffer = FloatArray(chunkSamples)

            while (!stopRequested.get()) {
                if (reloadRequested.compareAndSet(true, false)) {
                    runCatching { kws?.release() }
                    kws = createSpotter()
                    if (kws == null) {
                        stopSelf()
                        return
                    }
                }
                if (!shouldCaptureAudio()) {
                    try {
                        Thread.sleep(200L)
                    } catch (_: InterruptedException) {
                        break
                    }
                    continue
                }

                var recorder: AudioRecord? = null
                var agc: AutomaticGainControl? = null
                var ns: NoiseSuppressor? = null
                var aec: AcousticEchoCanceler? = null
                var stream: OnlineStream? = null
                var triggered = false
                val rollingRing = ArrayDeque<FloatArray>(PRE_ROLL_CHUNKS + 2)
                val bargeInAtStart = bargeInCallbackRef.get() != null
                try {
                    if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                        break
                    }
                    // 播报打断模式改用 VOICE_COMMUNICATION + 硬件 AEC 抑制外放自身回声
                    val audioSource = if (bargeInAtStart) {
                        MediaRecorder.AudioSource.VOICE_COMMUNICATION
                    } else {
                        AssistantStatusHelper.resolveAndroidAudioSource(this)
                    }
                    recorder = AudioRecord(
                        audioSource,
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
                    val sessionId = recorder.audioSessionId
                    runCatching {
                        if (AutomaticGainControl.isAvailable()) {
                            agc = AutomaticGainControl.create(sessionId)?.apply { enabled = true }
                        }
                    }
                    runCatching {
                        if (NoiseSuppressor.isAvailable()) {
                            ns = NoiseSuppressor.create(sessionId)?.apply { enabled = true }
                        }
                    }
                    if (bargeInAtStart) {
                        runCatching {
                            if (AcousticEchoCanceler.isAvailable()) {
                                aec = AcousticEchoCanceler.create(sessionId)?.apply { enabled = true }
                            }
                        }
                    }

                    val activeKws = kws ?: break
                    stream = activeKws.createStream("")
                    micActive.set(true)
                    recorder.startRecording()

                    var zeroReadStreak = 0
                    var digitalSilenceStreak = 0
                    while (shouldCaptureAudio()) {
                        // 若打断模式状态切换，重建 AudioRecord 以切换 AEC / 音源
                        if ((bargeInCallbackRef.get() != null) != bargeInAtStart) {
                            break
                        }
                        if (recorder.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
                            Log.w(TAG, "AudioRecord no longer recording, recreating")
                            break
                        }
                        val read = recorder.read(pcmBuffer, 0, pcmBuffer.size)
                        if (read <= 0) {
                            if (read < 0) break
                            if (++zeroReadStreak >= 20) {
                                Log.w(TAG, "AudioRecord stalled (20 zero reads), recreating")
                                break
                            }
                            continue
                        }
                        zeroReadStreak = 0
                        var allZero = true
                        val samples = if (read == floatBuffer.size) floatBuffer else FloatArray(read)
                        for (i in 0 until read) {
                            val s = pcmBuffer[i]
                            if (s.toInt() != 0) allZero = false
                            samples[i] = s / 32768.0f
                        }
                        if (allZero) {
                            // Android 10+ 被其他应用抢麦静音后会持续输出全 0 PCM；持续 ~3.9s 自动重建 AudioRecord 恢复收音
                            if (++digitalSilenceStreak >= 65) {
                                Log.w(TAG, "AudioRecord silenced (all-zero PCM), re-acquiring mic")
                                Thread.sleep(600L)
                                break
                            }
                        } else {
                            digitalSilenceStreak = 0
                        }
                        // 维护最近 1.2s 滚动缓冲，用于命中后的二级 ASR 误触核验
                        rollingRing.addLast(samples.copyOf(read))
                        while (rollingRing.size > PRE_ROLL_CHUNKS) {
                            rollingRing.removeFirst()
                        }

                        stream.acceptWaveform(samples, SAMPLE_RATE)
                        while (activeKws.isReady(stream)) {
                            activeKws.decode(stream)
                        }
                        val res = activeKws.getResult(stream)
                        if (res.keyword.isNotBlank()) {
                            activeKws.reset(stream)
                            val now = System.currentTimeMillis()
                            if (now - lastTriggerMs.get() >= COOLDOWN_MS) {
                                VoiceMetrics.recordWakeTriggered(this)
                                // 二级唤醒复核：仅在 ASR 已加载且开启复核时执行，静默过滤明显误触
                                if (AssistantStatusHelper.isWakeVerifyEnabled(this)
                                    && LocalStreamingAsr.isLoaded()
                                    && !LocalStreamingAsr.verifyWakeAudio(this, ArrayList(rollingRing))
                                ) {
                                    VoiceMetrics.recordWakeRejected(this)
                                    rollingRing.clear()
                                    continue
                                }
                                lastTriggerMs.set(now)
                                rollingRing.clear()

                                val bargeIn = bargeInCallbackRef.getAndSet(null)
                                if (bargeIn != null) {
                                    VoiceMetrics.recordBargeIn(this)
                                    Log.i(TAG, "Voice barge-in detected during TTS playback")
                                    setMicYielded(true)
                                    mainHandler.post(bargeIn)
                                    triggered = true
                                    break
                                }

                                VoiceMetrics.recordWakeConfirmed(this)
                                lastWakeElapsedMs.set(SystemClock.elapsedRealtime())
                                Log.i(TAG, "Wake word detected (confirmed)")
                                oneShotBuffer.clear()
                                // 立刻拉起浮层；在 LocalStreamingAsr 真正接管麦克风前继续桥接最多 480ms 音频，实现一句话连说不断字
                                onWakeWordTriggered()
                                val bridgeDeadline = SystemClock.elapsedRealtime() + 480L
                                while (!stopRequested.get() && !micYielded.get()
                                    && SystemClock.elapsedRealtime() < bridgeDeadline
                                ) {
                                    val r2 = recorder.read(pcmBuffer, 0, pcmBuffer.size)
                                    if (r2 <= 0) break
                                    val copy = FloatArray(r2)
                                    for (i in 0 until r2) copy[i] = pcmBuffer[i] / 32768.0f
                                    oneShotBuffer.offer(OneShotChunk(copy, SystemClock.elapsedRealtime()))
                                    while (oneShotBuffer.size > MAX_ONE_SHOT_CHUNKS) {
                                        oneShotBuffer.poll()
                                    }
                                }
                                triggered = true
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
                    runCatching { recorder?.stop() }
                    runCatching { agc?.release() }
                    runCatching { ns?.release() }
                    runCatching { aec?.release() }
                    runCatching { recorder?.release() }
                    runCatching { stream?.release() }
                    markMicReleased()
                }
                if (triggered && !stopRequested.get()) {
                    try {
                        Thread.sleep(400L)
                    } catch (_: InterruptedException) {
                        break
                    }
                }
            }
        } finally {
            runCatching { kws?.release() }
            if (workerSeq.get() == mySeq) {
                running.set(false)
            }
        }
    }

    private fun onWakeWordTriggered() {
        try {
            val vm = getSystemService(VibratorManager::class.java)
            val vibrator: Vibrator? = vm?.defaultVibrator
            vibrator?.vibrate(VibrationEffect.createOneShot(45L, VibrationEffect.DEFAULT_AMPLITUDE))
        } catch (_: Exception) {
        }
        val beforeSeq = AssistantOverlayView.lastShownSeq()
        // 主路径 1：系统特权 VoiceInteractionService.showSession（若默认助理已被系统绑定）
        // 主路径 2：已授权 SYSTEM_ALERT_WINDOW 的 TYPE_APPLICATION_OVERLAY 直接悬浮窗（100% 绕过 HyperOS MIUIOP 10021 后台弹窗拦截）
        // 兜底路径 3：HeartAssistantActivity（锁屏态或未授悬浮窗权限）
        val launchedViaVis = HeartAssistantService.tryShowSession(true)
        val launchedViaOverlay = !launchedViaVis && AssistantWindowHost.tryShow(this, true)
        if (!launchedViaVis && !launchedViaOverlay) {
            try {
                val launch = Intent(this, HeartAssistantActivity::class.java).apply {
                    addFlags(
                        Intent.FLAG_ACTIVITY_NEW_TASK
                            or Intent.FLAG_ACTIVITY_CLEAR_TOP
                            or Intent.FLAG_ACTIVITY_SINGLE_TOP
                    )
                    putExtra(HeartAssistantActivity.EXTRA_FROM_WAKE_WORD, true)
                }
                startActivity(launch)
            } catch (e: Exception) {
                Log.w(TAG, "Failed to launch HeartAssistantActivity on wake: ${e.message}")
                setMicYielded(false)
            }
        }
        // 拉起闭环确认：650ms 内若浮层未真正展现（如 HyperOS 静默吞掉后台 Activity），
        // 自动回退其它通道并给出高优横幅兜底，同时释放 micYielded 避免后续失聪。
        val app = applicationContext
        mainHandler.postDelayed({
            if (AssistantOverlayView.lastShownSeq() != beforeSeq || AssistantOverlayView.isAnySessionVisible()) {
                return@postDelayed
            }
            if (!launchedViaOverlay && AssistantWindowHost.tryShow(app, false)) {
                return@postDelayed
            }
            if (!launchedViaVis && HeartAssistantService.tryShowSession(true)) {
                return@postDelayed
            }
            if (launchedViaVis || launchedViaOverlay) {
                runCatching {
                    val fallback = Intent(app, HeartAssistantActivity::class.java).apply {
                        addFlags(
                            Intent.FLAG_ACTIVITY_NEW_TASK
                                or Intent.FLAG_ACTIVITY_CLEAR_TOP
                                or Intent.FLAG_ACTIVITY_SINGLE_TOP
                        )
                        putExtra(HeartAssistantActivity.EXTRA_FROM_WAKE_WORD, false)
                    }
                    app.startActivity(fallback)
                }
            }
            Log.w(TAG, "Assistant overlay did not appear within ${LAUNCH_VERIFY_DELAY_MS}ms; posting heads-up fallback")
            clearOneShotAudio()
            setMicYielded(false)
            postWakeFallbackNotification(app)
        }, LAUNCH_VERIFY_DELAY_MS)
    }

    private fun postWakeFallbackNotification(context: Context) {
        try {
            FocusService.channels(context)
            val open = Intent(context, HeartAssistantActivity::class.java).apply {
                addFlags(
                    Intent.FLAG_ACTIVITY_NEW_TASK
                        or Intent.FLAG_ACTIVITY_CLEAR_TOP
                        or Intent.FLAG_ACTIVITY_SINGLE_TOP
                )
                putExtra(HeartAssistantActivity.EXTRA_FROM_WAKE_WORD, false)
            }
            val pi = PendingIntent.getActivity(
                context,
                WAKE_FALLBACK_NOTIFICATION_ID,
                open,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val notice = Notification.Builder(context, FocusService.ALERT)
                .setSmallIcon(R.drawable.heartbeat)
                .setContentTitle("听到「$WAKE_WORD_LABEL」啦")
                .setContentText("系统暂缓了自动弹窗，轻点立刻打开「心」")
                .setCategory(Notification.CATEGORY_CALL)
                .setAutoCancel(true)
                .setTimeoutAfter(8000L)
                .setContentIntent(pi)
                .build()
            context.getSystemService(NotificationManager::class.java)
                ?.notify(WAKE_FALLBACK_NOTIFICATION_ID, notice)
        } catch (e: Exception) {
            Log.w(TAG, "Failed to post wake fallback notification: ${e.message}")
        }
    }
}
