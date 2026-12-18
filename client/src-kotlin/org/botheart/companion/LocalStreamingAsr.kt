package org.botheart.companion

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import com.k2fsa.sherpa.onnx.EndpointConfig
import com.k2fsa.sherpa.onnx.EndpointRule
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.OnlineModelConfig
import com.k2fsa.sherpa.onnx.OnlineRecognizer
import com.k2fsa.sherpa.onnx.OnlineRecognizerConfig
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.OnlineZipformer2CtcModelConfig
import com.k2fsa.sherpa.onnx.SileroVadModelConfig
import com.k2fsa.sherpa.onnx.Vad
import com.k2fsa.sherpa.onnx.VadModelConfig
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sqrt

/**
 * 本机高敏流式中文语音识别（Sherpa-ONNX Streaming Zipformer2 CTC int8 · v2）：
 * - 支持可配置音源（MIC / VOICE_RECOGNITION A/B）+ 蓝牙耳机通信设备路由 + 硬件 AGC/NS/AEC。
 * - 前置自适应底噪 + 过零率人声检测（若存在可选 silero_vad.onnx 则自动叠加神经 VAD）。
 * - 端点尾静音自适应：短句 1.05s、长句 1.55s、语气停顿 2.15s，不抢断且响应更快。
 * - 暴露 verifyWakeAudio 供 WakeWordService 做二级唤醒复核，抑制电视/背景人声误唤醒。
 * - 支持 5 分钟空闲自动释放 26MB 模型，降低后台常驻内存。
 */
object LocalStreamingAsr {
    interface Callback {
        fun onReady()
        fun onRmsLevel(level: Float)
        fun onPartial(text: String)
        fun onFinal(text: String)
        fun onError(message: String)
    }

    private const val TAG = "BotHeartAsr"
    private const val SAMPLE_RATE = 16000
    private const val CHUNK_SAMPLES = 960 // 60ms chunks for responsive waveform & low latency
    private const val INIT_RETRY_BACKOFF_MS = 30_000L
    private const val IDLE_RELEASE_MS = 5 * 60 * 1000L

    private class SessionState(val fromWakeWord: Boolean) {
        val active = AtomicBoolean(true)
        val finishRequested = AtomicBoolean(false)
        val cancelRequested = AtomicBoolean(false)
        @Volatile
        var thread: Thread? = null
    }

    private val main = Handler(Looper.getMainLooper())
    private val initLock = Any()
    @Volatile
    private var recognizer: OnlineRecognizer? = null
    @Volatile
    private var initFailedAtMs = 0L
    private val lastUsedAtMs = AtomicLong(0L)
    private val idleReleaseScheduled = AtomicBoolean(false)

    private val currentSession = AtomicReference<SessionState?>(null)

    @JvmStatic
    fun isRunning(): Boolean = currentSession.get()?.active?.get() == true

    @JvmStatic
    fun isLoaded(): Boolean = recognizer != null

    @JvmStatic
    fun warmupAsync(context: Context) {
        val app = context.applicationContext
        AsrTextNormalizer.refreshDynamicEntitiesAsync(app)
        Thread({ ensureRecognizer(app) }, "heart-asr-warmup").apply {
            isDaemon = true
            start()
        }
    }

    /** 非阻塞可用性检查：绝不在主线程同步加载 26MB ONNX 模型。 */
    @JvmStatic
    fun isAvailableNonBlocking(): Boolean {
        if (recognizer != null) return true
        val failedAt = initFailedAtMs
        return failedAt == 0L || (System.currentTimeMillis() - failedAt >= INIT_RETRY_BACKOFF_MS)
    }

    @JvmStatic
    fun isAvailable(context: Context): Boolean {
        return ensureRecognizer(context.applicationContext) != null
    }

    private fun touchUsage() {
        lastUsedAtMs.set(SystemClock.elapsedRealtime())
        if (idleReleaseScheduled.compareAndSet(false, true)) {
            main.postDelayed(idleReleaseTask, IDLE_RELEASE_MS)
        }
    }

    private val idleReleaseTask = object : Runnable {
        override fun run() {
            idleReleaseScheduled.set(false)
            if (isRunning() || recognizer == null) {
                if (recognizer != null && idleReleaseScheduled.compareAndSet(false, true)) {
                    main.postDelayed(this, IDLE_RELEASE_MS)
                }
                return
            }
            val elapsed = SystemClock.elapsedRealtime() - lastUsedAtMs.get()
            if (elapsed < IDLE_RELEASE_MS) {
                if (idleReleaseScheduled.compareAndSet(false, true)) {
                    main.postDelayed(this, (IDLE_RELEASE_MS - elapsed).coerceAtLeast(15_000L))
                }
                return
            }
            Thread({
                synchronized(initLock) {
                    if (!isRunning() && recognizer != null
                        && SystemClock.elapsedRealtime() - lastUsedAtMs.get() >= IDLE_RELEASE_MS
                    ) {
                        val stale = recognizer
                        recognizer = null
                        runCatching { stale?.release() }
                        Log.i(TAG, "Released idle Sherpa-ONNX ASR model after 5m inactivity")
                    }
                }
            }, "heart-asr-idle-release").apply {
                isDaemon = true
                start()
            }
        }
    }

    private fun ensureRecognizer(context: Context): OnlineRecognizer? {
        recognizer?.let {
            touchUsage()
            return it
        }
        val failedAt = initFailedAtMs
        if (failedAt > 0L && System.currentTimeMillis() - failedAt < INIT_RETRY_BACKOFF_MS) return null
        synchronized(initLock) {
            recognizer?.let {
                touchUsage()
                return it
            }
            val recheck = initFailedAtMs
            if (recheck > 0L && System.currentTimeMillis() - recheck < INIT_RETRY_BACKOFF_MS) return null
            return try {
                // 若外部已下载更新模型至 filesDir/models/asr，优先使用；否则使用内置 assets
                val localModel = File(context.filesDir, "models/asr/model.int8.onnx")
                val localTokens = File(context.filesDir, "models/asr/tokens.txt")
                val useFiles = localModel.isFile && localTokens.isFile
                val cfg = OnlineRecognizerConfig(
                    featConfig = FeatureConfig(sampleRate = SAMPLE_RATE, featureDim = 80),
                    modelConfig = OnlineModelConfig(
                        zipformer2Ctc = OnlineZipformer2CtcModelConfig(
                            model = if (useFiles) localModel.absolutePath else "asr/model.int8.onnx",
                        ),
                        tokens = if (useFiles) localTokens.absolutePath else "asr/tokens.txt",
                        numThreads = 2,
                        provider = "cpu",
                    ),
                    endpointConfig = EndpointConfig(
                        rule1 = EndpointRule(mustContainNonSilence = false, minTrailingSilence = 6.5f, minUtteranceLength = 0.0f),
                        rule2 = EndpointRule(mustContainNonSilence = true, minTrailingSilence = 1.6f, minUtteranceLength = 0.0f),
                        rule3 = EndpointRule(mustContainNonSilence = false, minTrailingSilence = 0.0f, minUtteranceLength = 25.0f),
                    ),
                    enableEndpoint = true,
                    decodingMethod = "greedy_search",
                )
                val rec = if (useFiles) OnlineRecognizer(null, cfg) else OnlineRecognizer(context.assets, cfg)
                recognizer = rec
                initFailedAtMs = 0L
                touchUsage()
                Log.i(TAG, "Sherpa-ONNX streaming zh ASR ready (source=${if (useFiles) "filesDir" else "assets"})")
                rec
            } catch (t: Throwable) {
                initFailedAtMs = System.currentTimeMillis()
                Log.e(TAG, "Init OnlineRecognizer failed: ${t.message}", t)
                null
            }
        }
    }

    /**
     * 二级唤醒复核：仅在模型已驻留内存时运行（零冷启阻塞），对唤醒前后 ~1.2s 音频做快速转写核验。
     * 返回 false 表示明显是电视/背景无关语句的误唤醒，应静默丢弃。
     */
    @JvmStatic
    fun verifyWakeAudio(context: Context, chunks: List<FloatArray>): Boolean {
        if (chunks.isEmpty()) return true
        val rec = recognizer ?: return true
        touchUsage()
        var stream: OnlineStream? = null
        return try {
            stream = rec.createStream("")
            for (c in chunks) {
                if (c.isNotEmpty()) {
                    stream.acceptWaveform(c, SAMPLE_RATE)
                    while (rec.isReady(stream)) {
                        rec.decode(stream)
                    }
                }
            }
            stream.acceptWaveform(FloatArray((SAMPLE_RATE * 0.2f).toInt()), SAMPLE_RATE)
            stream.inputFinished()
            while (rec.isReady(stream)) {
                rec.decode(stream)
            }
            val decoded = rec.getResult(stream).text ?: ""
            val matched = AsrTextNormalizer.matchesWakeWord(decoded)
            if (!matched) {
                Log.i(TAG, "Secondary wake verification rejected false trigger (len=${decoded.length})")
            }
            matched
        } catch (t: Throwable) {
            Log.w(TAG, "Secondary wake verification skipped: ${t.message}")
            true
        } finally {
            runCatching { stream?.release() }
        }
    }

    private fun tryCreateOptionalSileroVad(context: Context): Vad? {
        val local = File(context.filesDir, "models/silero_vad.onnx")
        return try {
            if (local.isFile && local.length() > 100_000L) {
                val cfg = VadModelConfig(
                    sileroVadModelConfig = SileroVadModelConfig(
                        model = local.absolutePath,
                        threshold = 0.45f,
                        minSilenceDuration = 0.45f,
                        minSpeechDuration = 0.16f,
                        windowSize = 512,
                    ),
                    sampleRate = SAMPLE_RATE,
                    numThreads = 1,
                    provider = "cpu",
                )
                Vad(null, cfg)
            } else {
                null
            }
        } catch (t: Throwable) {
            Log.w(TAG, "Optional Silero VAD unavailable, using adaptive energy+ZCR VAD: ${t.message}")
            null
        }
    }

    /** 若已连接蓝牙通话耳机（SCO/BLE Headset），将通信音频设备路由到耳机麦。 */
    private fun acquireBluetoothMicIfAvailable(app: Context): AudioManager? {
        val am = app.getSystemService(AudioManager::class.java) ?: return null
        return try {
            val btDevice = am.availableCommunicationDevices.firstOrNull { dev ->
                dev.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO
                    || dev.type == AudioDeviceInfo.TYPE_BLE_HEADSET
            }
            if (btDevice != null && am.setCommunicationDevice(btDevice)) {
                Log.i(TAG, "Routed ASR input to Bluetooth headset (type=${btDevice.type})")
                am
            } else {
                null
            }
        } catch (t: Throwable) {
            Log.w(TAG, "Bluetooth headset routing skipped: ${t.message}")
            null
        }
    }

    @JvmStatic
    fun start(context: Context, callback: Callback) {
        start(context, false, callback)
    }

    @JvmStatic
    fun start(context: Context, fromWakeWord: Boolean, callback: Callback) {
        val app = context.applicationContext
        if (app.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            main.post { callback.onError("请先授予麦克风权限。") }
            return
        }
        AsrTextNormalizer.refreshDynamicEntitiesAsync(app)
        if (!fromWakeWord) {
            WakeWordService.clearOneShotAudio()
        }
        val prev = currentSession.getAndSet(null)
        if (prev != null) {
            prev.cancelRequested.set(true)
            prev.finishRequested.set(true)
            prev.active.set(false)
            prev.thread?.interrupt()
        }
        WakeWordService.setMicYielded(true)

        val session = SessionState(fromWakeWord)
        currentSession.set(session)
        val t = Thread({ runSession(app, session, prev?.thread, callback) }, "heart-asr-session").apply {
            isDaemon = true
        }
        session.thread = t
        t.start()
    }

    @JvmStatic
    fun stop(cancel: Boolean) {
        val s = currentSession.get() ?: return
        if (cancel) {
            s.cancelRequested.set(true)
            WakeWordService.clearOneShotAudio()
            currentSession.compareAndSet(s, null)
        }
        s.finishRequested.set(true)
        s.active.set(false)
        if (cancel) {
            s.thread?.interrupt()
        }
    }

    private fun runSession(app: Context, session: SessionState, prevThread: Thread?, callback: Callback) {
        if (prevThread != null && prevThread != Thread.currentThread()) {
            try {
                prevThread.join(400L)
            } catch (_: InterruptedException) {
                return
            }
        }
        if (session.cancelRequested.get()) return
        // 等待离线唤醒词服务彻底释放 AudioRecord，避免抢麦
        WakeWordService.waitUntilMicReleased(550L)
        if (session.cancelRequested.get()) return

        val rec = ensureRecognizer(app)
        if (rec == null) {
            session.active.set(false)
            currentSession.compareAndSet(session, null)
            VoiceMetrics.recordAsrOutcome(app, false, true)
            main.post { callback.onError("本机流式语音模型未就绪。") }
            return
        }

        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(CHUNK_SAMPLES * 4)

        var btAudioManager: AudioManager? = null
        var audioRecord: AudioRecord? = null
        var agc: AutomaticGainControl? = null
        var ns: NoiseSuppressor? = null
        var aec: AcousticEchoCanceler? = null
        var stream: OnlineStream? = null
        var sileroVad: Vad? = null

        try {
            if (app.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                VoiceMetrics.recordAsrOutcome(app, false, true)
                main.post { callback.onError("缺少麦克风权限。") }
                return
            }
            btAudioManager = acquireBluetoothMicIfAvailable(app)
            val audioSource = AssistantStatusHelper.resolveAndroidAudioSource(app)
            audioRecord = AudioRecord(
                audioSource,
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                minBuf * 3,
            )
            if (audioRecord.state != AudioRecord.STATE_INITIALIZED) {
                VoiceMetrics.recordAsrOutcome(app, false, true)
                main.post { callback.onError("麦克风暂时不可用，请重试。") }
                return
            }
            val sessionId = audioRecord.audioSessionId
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
            runCatching {
                if (AcousticEchoCanceler.isAvailable()) {
                    aec = AcousticEchoCanceler.create(sessionId)?.apply { enabled = true }
                }
            }

            sileroVad = tryCreateOptionalSileroVad(app)
            stream = rec.createStream("")
            audioRecord.startRecording()
            main.post { callback.onReady() }

            val pcm = ShortArray(CHUNK_SAMPLES)
            val floats = FloatArray(CHUNK_SAMPLES)
            var lastPartial = ""
            val startedAtMs = System.currentTimeMillis()
            var lastSpeechAtMs = startedAtMs
            var firstSpeechAtMs = 0L
            var sawSpeechText = false
            var sawVoiceOnset = false
            var noiseFloor = 0.008f
            var calibratedFrames = 0
            val preSpeechTimeoutMs = if (session.fromWakeWord) 3800L else 5000L

            // 优先灌入 One-Shot 唤醒过渡期桥接的 PCM 音频帧，保证喊完「小心小心」连说不断字
            val bridged = if (session.fromWakeWord) WakeWordService.drainOneShotAudio() else emptyList()
            if (bridged.isNotEmpty()) {
                for (chunk in bridged) {
                    if (session.cancelRequested.get()) break
                    stream.acceptWaveform(chunk, SAMPLE_RATE)
                    while (rec.isReady(stream)) {
                        rec.decode(stream)
                    }
                }
                val preText = AsrTextNormalizer.normalize(rec.getResult(stream).text)
                if (preText.isNotEmpty() && !session.cancelRequested.get()) {
                    lastPartial = preText
                    sawSpeechText = true
                    sawVoiceOnset = true
                    firstSpeechAtMs = System.currentTimeMillis()
                    lastSpeechAtMs = firstSpeechAtMs
                    main.post { callback.onPartial(preText) }
                }
            }

            while (session.active.get() && !session.finishRequested.get() && !session.cancelRequested.get()) {
                val read = audioRecord.read(pcm, 0, pcm.size)
                if (read <= 0) {
                    if (read < 0) break
                    continue
                }
                var sumSq = 0.0
                var zeroCrossings = 0
                var prevSign = 0
                val samples = if (read == floats.size) floats else FloatArray(read)
                for (i in 0 until read) {
                    val v = pcm[i] / 32768.0f
                    samples[i] = v
                    sumSq += v * v
                    val sign = if (v >= 0f) 1 else -1
                    if (prevSign != 0 && sign != prevSign) zeroCrossings++
                    prevSign = sign
                }
                val rms = sqrt(sumSq / read).toFloat()
                val zcr = zeroCrossings.toFloat() / read.toFloat()
                // 将人声典型 RMS (0.006..0.16) 映射到直观的 0..1 波形条高度
                val level = min(1.0f, ((rms - 0.004f) / 0.11f).coerceAtLeast(0f))
                main.post { callback.onRmsLevel(level) }

                // 自适应环境底噪标定（前 3 帧约 180ms 快速估计，静音段慢速跟踪）
                if (calibratedFrames < 3) {
                    noiseFloor = if (calibratedFrames == 0) rms.coerceIn(0.003f, 0.025f)
                    else (noiseFloor * 0.6f + rms.coerceIn(0.003f, 0.025f) * 0.4f)
                    calibratedFrames++
                }
                val speechThreshold = max(0.011f, noiseFloor * 2.35f)
                val energySpeech = rms > speechThreshold && zcr in 0.015f..0.48f
                val sileroSpeech = if (sileroVad != null) {
                    runCatching {
                        sileroVad.acceptWaveform(samples)
                        sileroVad.isSpeechDetected()
                    }.getOrDefault(false)
                } else {
                    false
                }
                val isVoiceFrame = energySpeech || sileroSpeech
                if (!isVoiceFrame && !sawVoiceOnset) {
                    noiseFloor = (noiseFloor * 0.92f + rms.coerceIn(0.003f, 0.025f) * 0.08f)
                }

                stream.acceptWaveform(samples, SAMPLE_RATE)
                while (rec.isReady(stream)) {
                    rec.decode(stream)
                }
                val current = AsrTextNormalizer.normalize(rec.getResult(stream).text)
                val now = System.currentTimeMillis()
                if (current.isNotEmpty() && current != lastPartial) {
                    lastPartial = current
                    sawSpeechText = true
                    if (!sawVoiceOnset) {
                        sawVoiceOnset = true
                        firstSpeechAtMs = now
                    }
                    lastSpeechAtMs = now
                    val snap = current
                    main.post { callback.onPartial(snap) }
                } else if (isVoiceFrame) {
                    if (!sawVoiceOnset) {
                        sawVoiceOnset = true
                        firstSpeechAtMs = now
                    }
                    lastSpeechAtMs = now
                }

                // 自适应尾静音窗口：短句更快收尾，长句与语气词停顿给予充分缓冲
                val speechDurMs = if (firstSpeechAtMs > 0L) (now - firstSpeechAtMs) else 0L
                val trailingLimitMs = when {
                    AsrTextNormalizer.hasTrailingHesitation(lastPartial) -> 2150L
                    speechDurMs < 2000L -> 1050L
                    else -> 1550L
                }

                if (rec.isEndpoint(stream)) {
                    if (sawSpeechText && (now - lastSpeechAtMs >= 850L || !AsrTextNormalizer.hasTrailingHesitation(lastPartial))) {
                        Log.i(TAG, "Endpoint reached (len=${lastPartial.length}, dur=${speechDurMs}ms)")
                        break
                    } else if (!sawVoiceOnset && now - startedAtMs >= preSpeechTimeoutMs) {
                        break
                    } else if (!sawSpeechText) {
                        rec.reset(stream)
                    }
                }
                // 未检测到任何开口人声：及时结束提示，不再长时间空等
                if (!sawVoiceOnset && now - startedAtMs >= preSpeechTimeoutMs) break
                // 仅检测到能量波动但长时间无字：最多再等 3.2s
                if (sawVoiceOnset && !sawSpeechText && now - lastSpeechAtMs >= 3200L) break
                // 已有识别文字后按自适应尾静音收尾
                if (sawSpeechText && now - lastSpeechAtMs >= trailingLimitMs) break
            }

            if (session.cancelRequested.get()) {
                main.post { callback.onRmsLevel(0f) }
                return
            }

            // 灌入 0.35s 尾静音冲刷 CTC 尾部字
            stream.acceptWaveform(FloatArray((SAMPLE_RATE * 0.35f).toInt()), SAMPLE_RATE)
            stream.inputFinished()
            while (rec.isReady(stream)) {
                rec.decode(stream)
            }
            val finalText = AsrTextNormalizer.normalize(rec.getResult(stream).text).ifEmpty { lastPartial }
            if (session.cancelRequested.get()) {
                main.post { callback.onRmsLevel(0f) }
                return
            }
            touchUsage()
            VoiceMetrics.recordAsrOutcome(app, finalText.isNotBlank(), false)
            main.post {
                if (session.cancelRequested.get()) {
                    callback.onRmsLevel(0f)
                    return@post
                }
                callback.onRmsLevel(0f)
                if (finalText.isNotBlank()) {
                    callback.onFinal(finalText)
                } else {
                    callback.onError("没听清，点一下麦克风再说一遍吧。")
                }
            }
        } catch (_: InterruptedException) {
            main.post { callback.onRmsLevel(0f) }
        } catch (t: Throwable) {
            Log.w(TAG, "Local ASR session error: ${t.message}", t)
            if (!session.cancelRequested.get()) {
                VoiceMetrics.recordAsrOutcome(app, false, true)
                main.post {
                    callback.onRmsLevel(0f)
                    callback.onError("本地语音识别异常，请重试或直接输入。")
                }
            }
        } finally {
            session.active.set(false)
            currentSession.compareAndSet(session, null)
            runCatching { audioRecord?.stop() }
            runCatching { agc?.release() }
            runCatching { ns?.release() }
            runCatching { aec?.release() }
            runCatching { audioRecord?.release() }
            runCatching { stream?.release() }
            runCatching { sileroVad?.release() }
            runCatching { btAudioManager?.clearCommunicationDevice() }
        }
    }
}
