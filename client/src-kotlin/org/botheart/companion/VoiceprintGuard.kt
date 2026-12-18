package org.botheart.companion

import android.content.Context
import android.util.Log
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.SpeakerEmbeddingExtractor
import com.k2fsa.sherpa.onnx.SpeakerEmbeddingExtractorConfig
import com.k2fsa.sherpa.onnx.SpeakerEmbeddingManager
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import android.util.Base64

/**
 * 可选本机声纹门禁（仅管控机，不管聊天 · 默认关闭）：
 * - 声纹特征向量仅存于本机应用私有 SharedPreferences，绝不上传云端。
 * - 依赖可选本机模型 filesDir/models/speaker.onnx（Sherpa-ONNX SpeakerEmbeddingExtractor）。
 * - 未开启或未录入声纹时不影响现有流程；声纹不匹配时仅触发点屏确认卡，不能替代高危确认卡。
 */
object VoiceprintGuard {
    private const val TAG = "BotHeartVoiceprint"
    private const val PREFS = "heart_voiceprint_prefs"
    private const val KEY_ENABLED = "voiceprint_enabled"
    private const val KEY_OWNER_EMBEDDING = "owner_embedding_b64"
    private const val OWNER_SPEAKER_ID = "owner"
    private const val SAMPLE_RATE = 16000
    private const val DEFAULT_THRESHOLD = 0.58f

    private val lock = Any()
    @Volatile
    private var extractor: SpeakerEmbeddingExtractor? = null

    @JvmStatic
    fun modelFile(context: Context): File = File(context.applicationContext.filesDir, "models/speaker.onnx")

    @JvmStatic
    fun isModelInstalled(context: Context): Boolean {
        val f = modelFile(context)
        return f.isFile && f.length() > 100_000L
    }

    @JvmStatic
    fun isEnabled(context: Context): Boolean {
        val sp = context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        return sp.getBoolean(KEY_ENABLED, false) && hasEnrolledOwner(context) && isModelInstalled(context)
    }

    @JvmStatic
    fun setEnabled(context: Context, enable: Boolean) {
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit().putBoolean(KEY_ENABLED, enable).apply()
    }

    @JvmStatic
    fun hasEnrolledOwner(context: Context): Boolean {
        val raw = context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .getString(KEY_OWNER_EMBEDDING, null)
        return !raw.isNullOrBlank()
    }

    @JvmStatic
    fun clearEnrollment(context: Context) {
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit().remove(KEY_OWNER_EMBEDDING).putBoolean(KEY_ENABLED, false).apply()
    }

    private fun ensureExtractor(context: Context): SpeakerEmbeddingExtractor? {
        extractor?.let { return it }
        val file = modelFile(context)
        if (!file.isFile) return null
        synchronized(lock) {
            extractor?.let { return it }
            return try {
                val cfg = SpeakerEmbeddingExtractorConfig(
                    model = file.absolutePath,
                    numThreads = 1,
                    debug = false,
                    provider = "cpu",
                )
                SpeakerEmbeddingExtractor(null, cfg).also { extractor = it }
            } catch (t: Throwable) {
                Log.w(TAG, "Init SpeakerEmbeddingExtractor failed: ${t.message}")
                null
            }
        }
    }

    private fun extractEmbedding(context: Context, pcm: FloatArray): FloatArray? {
        if (pcm.size < SAMPLE_RATE / 2) return null
        val ext = ensureExtractor(context) ?: return null
        var stream: OnlineStream? = null
        return try {
            stream = ext.createStream()
            stream.acceptWaveform(pcm, SAMPLE_RATE)
            stream.inputFinished()
            if (!ext.isReady(stream)) return null
            ext.compute(stream)
        } catch (t: Throwable) {
            Log.w(TAG, "Extract voiceprint failed: ${t.message}")
            null
        } finally {
            runCatching { stream?.release() }
        }
    }

    /** 录入多条主人语音样本（推荐 3 句），求平均归一化特征存于本机私有存储。 */
    @JvmStatic
    fun enrollOwner(context: Context, utterances: List<FloatArray>): Boolean {
        if (utterances.isEmpty()) return false
        val embeddings = utterances.mapNotNull { extractEmbedding(context, it) }
        if (embeddings.isEmpty()) return false
        val dim = embeddings[0].size
        if (dim <= 0 || embeddings.any { it.size != dim }) return false
        val mean = FloatArray(dim)
        for (vec in embeddings) {
            for (i in 0 until dim) mean[i] += vec[i]
        }
        var normSq = 0.0
        for (i in 0 until dim) {
            mean[i] /= embeddings.size.toFloat()
            normSq += mean[i] * mean[i]
        }
        val norm = kotlin.math.sqrt(normSq).toFloat().coerceAtLeast(1e-6f)
        for (i in 0 until dim) mean[i] /= norm

        val bb = ByteBuffer.allocate(dim * 4).order(ByteOrder.LITTLE_ENDIAN)
        for (v in mean) bb.putFloat(v)
        val b64 = Base64.encodeToString(bb.array(), Base64.NO_WRAP)
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit().putString(KEY_OWNER_EMBEDDING, b64).apply()
        return true
    }

    /** 校验本轮语音是否匹配已录入的主人声纹；仅在声纹门禁开启时生效，异常时 fail-closed 返回 false 交由点屏确认。 */
    @JvmStatic
    fun verifyOwner(context: Context, pcm: FloatArray): Boolean {
        if (!isEnabled(context)) return true
        val stored = loadOwnerEmbedding(context) ?: return false
        val probe = extractEmbedding(context, pcm) ?: return false
        if (probe.size != stored.size) return false
        var mgr: SpeakerEmbeddingManager? = null
        return try {
            mgr = SpeakerEmbeddingManager(stored.size)
            mgr.add(OWNER_SPEAKER_ID, stored)
            mgr.verify(OWNER_SPEAKER_ID, probe, DEFAULT_THRESHOLD)
        } catch (t: Throwable) {
            Log.w(TAG, "Verify voiceprint failed: ${t.message}")
            false
        } finally {
            runCatching { mgr?.release() }
        }
    }

    private fun loadOwnerEmbedding(context: Context): FloatArray? {
        val raw = context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .getString(KEY_OWNER_EMBEDDING, null) ?: return null
        return try {
            val bytes = Base64.decode(raw, Base64.DEFAULT)
            if (bytes.size % 4 != 0 || bytes.isEmpty()) return null
            val bb = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
            FloatArray(bytes.size / 4) { bb.float }
        } catch (_: Throwable) {
            null
        }
    }
}
