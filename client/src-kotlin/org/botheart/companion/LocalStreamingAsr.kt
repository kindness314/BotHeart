package org.botheart.companion

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.k2fsa.sherpa.onnx.EndpointConfig
import com.k2fsa.sherpa.onnx.EndpointRule
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.OnlineModelConfig
import com.k2fsa.sherpa.onnx.OnlineRecognizer
import com.k2fsa.sherpa.onnx.OnlineRecognizerConfig
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.OnlineZipformer2CtcModelConfig
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.min
import kotlin.math.sqrt

/**
 * 本机高敏流式中文语音识别（Sherpa-ONNX Streaming Zipformer2 CTC int8）。
 *
 * 彻底替代不稳定的系统 MiBrain AsrService（消除 40010008 / 50010004 报错与过激截断）：
 * - 使用 AudioSource.MIC + 硬件 AGC / 降噪 / 回声消除，显著提升近距与中距收音灵敏度。
 * - 实时回调标准化音量（0..1）驱动界面声波条，说话立刻可见反馈。
 * - 内置宽松端点检测：未开口最多等 6.5s，开口后停顿 1.35s 自然收尾，不抢断用户长句。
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

    private val main = Handler(Looper.getMainLooper())
    private val initLock = Any()
    @Volatile
    private var recognizer: OnlineRecognizer? = null
    @Volatile
    private var initFailed = false

    private val active = AtomicBoolean(false)
    private val finishRequested = AtomicBoolean(false)
    private val cancelRequested = AtomicBoolean(false)
    @Volatile
    private var worker: Thread? = null

    @JvmStatic
    fun warmupAsync(context: Context) {
        val app = context.applicationContext
        Thread({ ensureRecognizer(app) }, "heart-asr-warmup").apply {
            isDaemon = true
            start()
        }
    }

    @JvmStatic
    fun isAvailable(context: Context): Boolean {
        if (initFailed) return false
        return ensureRecognizer(context.applicationContext) != null
    }

    private fun ensureRecognizer(context: Context): OnlineRecognizer? {
        recognizer?.let { return it }
        if (initFailed) return null
        synchronized(initLock) {
            recognizer?.let { return it }
            if (initFailed) return null
            return try {
                val cfg = OnlineRecognizerConfig(
                    featConfig = FeatureConfig(sampleRate = SAMPLE_RATE, featureDim = 80),
                    modelConfig = OnlineModelConfig(
                        zipformer2Ctc = OnlineZipformer2CtcModelConfig(
                            model = "asr/model.int8.onnx",
                        ),
                        tokens = "asr/tokens.txt",
                        numThreads = 2,
                        provider = "cpu",
                    ),
                    endpointConfig = EndpointConfig(
                        rule1 = EndpointRule(mustContainNonSilence = false, minTrailingSilence = 6.5f, minUtteranceLength = 0.0f),
                        rule2 = EndpointRule(mustContainNonSilence = true, minTrailingSilence = 1.35f, minUtteranceLength = 0.0f),
                        rule3 = EndpointRule(mustContainNonSilence = false, minTrailingSilence = 0.0f, minUtteranceLength = 25.0f),
                    ),
                    enableEndpoint = true,
                    decodingMethod = "greedy_search",
                )
                OnlineRecognizer(context.assets, cfg).also {
                    recognizer = it
                    Log.i(TAG, "Sherpa-ONNX streaming zh ASR ready")
                }
            } catch (t: Throwable) {
                initFailed = true
                Log.e(TAG, "Init OnlineRecognizer failed: ${t.message}", t)
                null
            }
        }
    }

    @JvmStatic
    fun start(context: Context, callback: Callback) {
        val app = context.applicationContext
        if (app.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            main.post { callback.onError("请先授予麦克风权限。") }
            return
        }
        stop(cancel = true)
        WakeWordService.setMicYielded(true)

        active.set(true)
        finishRequested.set(false)
        cancelRequested.set(false)
        worker = Thread({ runSession(app, callback) }, "heart-asr-session").apply {
            isDaemon = true
            start()
        }
    }

    @JvmStatic
    fun stop(cancel: Boolean) {
        if (cancel) cancelRequested.set(true)
        finishRequested.set(true)
        active.set(false)
        val t = worker
        if (t != null && t != Thread.currentThread()) {
            t.interrupt()
            try {
                t.join(250L)
            } catch (_: InterruptedException) {
            }
        }
        worker = null
    }

    private fun runSession(app: Context, callback: Callback) {
        // 等待离线唤醒词服务彻底释放 AudioRecord，避免抢麦
        WakeWordService.waitUntilMicReleased(350L)

        val rec = ensureRecognizer(app)
        if (rec == null) {
            active.set(false)
            main.post { callback.onError("本机流式语音模型未就绪。") }
            return
        }

        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(CHUNK_SAMPLES * 4)

        var audioRecord: AudioRecord? = null
        var agc: AutomaticGainControl? = null
        var ns: NoiseSuppressor? = null
        var aec: AcousticEchoCanceler? = null
        var stream: OnlineStream? = null

        try {
            if (app.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                main.post { callback.onError("缺少麦克风权限。") }
                return
            }
            audioRecord = AudioRecord(
                MediaRecorder.AudioSource.MIC,
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                minBuf * 2,
            )
            if (audioRecord.state != AudioRecord.STATE_INITIALIZED) {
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

            stream = rec.createStream("")
            audioRecord.startRecording()
            main.post { callback.onReady() }

            val pcm = ShortArray(CHUNK_SAMPLES)
            val floats = FloatArray(CHUNK_SAMPLES)
            var lastPartial = ""
            var lastSpeechAtMs = System.currentTimeMillis()
            val startedAtMs = lastSpeechAtMs
            var sawSpeech = false

            // 优先灌入 One-Shot 唤醒过渡期桥接的 PCM 音频帧，保证喊完「小心小心」连说不断字
            val bridged = WakeWordService.drainOneShotAudio()
            if (bridged.isNotEmpty()) {
                for (chunk in bridged) {
                    stream.acceptWaveform(chunk, SAMPLE_RATE)
                    while (rec.isReady(stream)) {
                        rec.decode(stream)
                    }
                }
                val preText = AsrTextNormalizer.normalize(rec.getResult(stream).text)
                if (preText.isNotEmpty()) {
                    lastPartial = preText
                    sawSpeech = true
                    lastSpeechAtMs = System.currentTimeMillis()
                    main.post { callback.onPartial(preText) }
                }
            }

            while (active.get() && !finishRequested.get() && !cancelRequested.get()) {
                val read = audioRecord.read(pcm, 0, pcm.size)
                if (read <= 0) {
                    if (read < 0) break
                    continue
                }
                var sumSq = 0.0
                val samples = if (read == floats.size) floats else FloatArray(read)
                for (i in 0 until read) {
                    val v = pcm[i] / 32768.0f
                    samples[i] = v
                    sumSq += v * v
                }
                val rms = sqrt(sumSq / read).toFloat()
                // 将人声典型 RMS (0.006..0.16) 映射到直观的 0..1 波形条高度
                val level = min(1.0f, ((rms - 0.004f) / 0.11f).coerceAtLeast(0f))
                main.post { callback.onRmsLevel(level) }

                stream.acceptWaveform(samples, SAMPLE_RATE)
                while (rec.isReady(stream)) {
                    rec.decode(stream)
                }
                val current = AsrTextNormalizer.normalize(rec.getResult(stream).text)
                val now = System.currentTimeMillis()
                if (current.isNotEmpty() && current != lastPartial) {
                    lastPartial = current
                    sawSpeech = true
                    lastSpeechAtMs = now
                    val snap = current
                    main.post { callback.onPartial(snap) }
                } else if (rms > 0.022f) {
                    lastSpeechAtMs = now
                }

                if (rec.isEndpoint(stream)) {
                    if (sawSpeech) {
                        Log.i(TAG, "Endpoint reached with text: $lastPartial")
                        break
                    } else if (now - startedAtMs >= 6500L) {
                        break
                    } else {
                        rec.reset(stream)
                    }
                }
                // 额外静音兜底，防止极安静环境下长时间挂起
                if (!sawSpeech && now - startedAtMs >= 7000L) break
                if (sawSpeech && now - lastSpeechAtMs >= 1650L) break
            }

            if (cancelRequested.get()) {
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
            main.post {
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
            main.post {
                callback.onRmsLevel(0f)
                callback.onError("本地语音识别异常，请重试或直接输入。")
            }
        } finally {
            active.set(false)
            runCatching { audioRecord?.stop() }
            runCatching { agc?.release() }
            runCatching { ns?.release() }
            runCatching { aec?.release() }
            runCatching { audioRecord?.release() }
            runCatching { stream?.release() }
        }
    }
}
