package org.botheart.companion;

import android.content.Context;
import android.content.SharedPreferences;
import java.util.Locale;
import org.json.JSONObject;

/**
 * 语音交互链路纯数值指标采集（仅存数字计数与耗时统计，绝不记录音频、识别文字或任何隐私内容）。
 * 随设备能力清单定期上报，支撑收音模式 A/B 调优、误唤醒评估与首音延迟观测。
 */
public final class VoiceMetrics {
    private static final String PREFS = "heart_voice_metrics";

    private static final String K_WAKE_TRIGGERS = "wake_triggers";
    private static final String K_WAKE_CONFIRMED = "wake_confirmed";
    private static final String K_WAKE_REJECTED = "wake_rejected";
    private static final String K_WAKE_OVERLAY_SUM_MS = "wake_overlay_sum_ms";
    private static final String K_WAKE_OVERLAY_COUNT = "wake_overlay_count";
    private static final String K_ASR_SESSIONS = "asr_sessions";
    private static final String K_ASR_EMPTY = "asr_empty";
    private static final String K_ASR_ERROR = "asr_error";
    private static final String K_TTS_FIRST_AUDIO_SUM_MS = "tts_first_audio_sum_ms";
    private static final String K_TTS_FIRST_AUDIO_COUNT = "tts_first_audio_count";
    private static final String K_BARGE_IN = "barge_in";
    private static final String K_FAST_PATH_HITS = "fast_path_hits";

    private VoiceMetrics() {}

    private static SharedPreferences prefs(Context ctx) {
        return ctx.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    private static void inc(Context ctx, String key, long delta) {
        if (ctx == null || delta == 0L) return;
        try {
            SharedPreferences sp = prefs(ctx);
            synchronized (VoiceMetrics.class) {
                long cur = sp.getLong(key, 0L);
                sp.edit().putLong(key, Math.max(0L, cur + delta)).apply();
            }
        } catch (Throwable ignored) {
        }
    }

    public static void recordWakeTriggered(Context ctx) {
        inc(ctx, K_WAKE_TRIGGERS, 1L);
    }

    public static void recordWakeConfirmed(Context ctx) {
        inc(ctx, K_WAKE_CONFIRMED, 1L);
    }

    public static void recordWakeRejected(Context ctx) {
        inc(ctx, K_WAKE_REJECTED, 1L);
    }

    public static void recordWakeOverlayLatency(Context ctx, long latencyMs) {
        if (ctx == null || latencyMs < 0L || latencyMs > 15_000L) return;
        synchronized (VoiceMetrics.class) {
            try {
                SharedPreferences sp = prefs(ctx);
                sp.edit()
                        .putLong(K_WAKE_OVERLAY_SUM_MS, sp.getLong(K_WAKE_OVERLAY_SUM_MS, 0L) + latencyMs)
                        .putLong(K_WAKE_OVERLAY_COUNT, sp.getLong(K_WAKE_OVERLAY_COUNT, 0L) + 1L)
                        .apply();
            } catch (Throwable ignored) {
            }
        }
    }

    public static void recordAsrOutcome(Context ctx, boolean hasText, boolean isError) {
        if (ctx == null) return;
        synchronized (VoiceMetrics.class) {
            try {
                SharedPreferences sp = prefs(ctx);
                SharedPreferences.Editor ed = sp.edit()
                        .putLong(K_ASR_SESSIONS, sp.getLong(K_ASR_SESSIONS, 0L) + 1L);
                if (!hasText && !isError) {
                    ed.putLong(K_ASR_EMPTY, sp.getLong(K_ASR_EMPTY, 0L) + 1L);
                }
                if (isError) {
                    ed.putLong(K_ASR_ERROR, sp.getLong(K_ASR_ERROR, 0L) + 1L);
                }
                ed.apply();
            } catch (Throwable ignored) {
            }
        }
    }

    public static void recordFirstAudioLatency(Context ctx, long latencyMs) {
        if (ctx == null || latencyMs < 0L || latencyMs > 30_000L) return;
        synchronized (VoiceMetrics.class) {
            try {
                SharedPreferences sp = prefs(ctx);
                sp.edit()
                        .putLong(K_TTS_FIRST_AUDIO_SUM_MS, sp.getLong(K_TTS_FIRST_AUDIO_SUM_MS, 0L) + latencyMs)
                        .putLong(K_TTS_FIRST_AUDIO_COUNT, sp.getLong(K_TTS_FIRST_AUDIO_COUNT, 0L) + 1L)
                        .apply();
            } catch (Throwable ignored) {
            }
        }
    }

    public static void recordBargeIn(Context ctx) {
        inc(ctx, K_BARGE_IN, 1L);
    }

    public static void recordFastPathHit(Context ctx) {
        inc(ctx, K_FAST_PATH_HITS, 1L);
    }

    public static JSONObject toJson(Context ctx) {
        var obj = new JSONObject();
        if (ctx == null) return obj;
        try {
            SharedPreferences sp = prefs(ctx);
            long wakeTriggers = sp.getLong(K_WAKE_TRIGGERS, 0L);
            long wakeConfirmed = sp.getLong(K_WAKE_CONFIRMED, 0L);
            long wakeRejected = sp.getLong(K_WAKE_REJECTED, 0L);
            long wakeLatSum = sp.getLong(K_WAKE_OVERLAY_SUM_MS, 0L);
            long wakeLatCnt = sp.getLong(K_WAKE_OVERLAY_COUNT, 0L);
            long asrSessions = sp.getLong(K_ASR_SESSIONS, 0L);
            long asrEmpty = sp.getLong(K_ASR_EMPTY, 0L);
            long asrError = sp.getLong(K_ASR_ERROR, 0L);
            long ttsSum = sp.getLong(K_TTS_FIRST_AUDIO_SUM_MS, 0L);
            long ttsCnt = sp.getLong(K_TTS_FIRST_AUDIO_COUNT, 0L);
            long bargeIn = sp.getLong(K_BARGE_IN, 0L);
            long fastPath = sp.getLong(K_FAST_PATH_HITS, 0L);

            obj.put("wake_triggers", wakeTriggers);
            obj.put("wake_confirmed", wakeConfirmed);
            obj.put("wake_rejected", wakeRejected);
            obj.put("wake_overlay_avg_ms", wakeLatCnt > 0 ? Math.round((double) wakeLatSum / wakeLatCnt) : 0L);
            obj.put("asr_sessions", asrSessions);
            obj.put("asr_empty", asrEmpty);
            obj.put("asr_error", asrError);
            obj.put("asr_empty_rate", asrSessions > 0 ? Math.round(asrEmpty * 1000.0 / asrSessions) / 1000.0 : 0.0);
            obj.put("tts_first_audio_avg_ms", ttsCnt > 0 ? Math.round((double) ttsSum / ttsCnt) : 0L);
            obj.put("tts_first_audio_samples", ttsCnt);
            obj.put("barge_in_count", bargeIn);
            obj.put("fast_path_hits", fastPath);
        } catch (Throwable ignored) {
        }
        return obj;
    }

    public static String formatCompactSummary(Context ctx) {
        JSONObject j = toJson(ctx);
        long wake = j.optLong("wake_confirmed", 0L);
        long rej = j.optLong("wake_rejected", 0L);
        long asr = j.optLong("asr_sessions", 0L);
        long empty = j.optLong("asr_empty", 0L);
        long ttsAvg = j.optLong("tts_first_audio_avg_ms", 0L);
        long fast = j.optLong("fast_path_hits", 0L);
        if (wake == 0 && asr == 0 && ttsAvg == 0 && fast == 0) {
            return "暂无语音统计数据";
        }
        return String.format(
                Locale.ROOT,
                "唤醒 %d（拦误触 %d）· 识别 %d（空 %d）· 首音 %dms · 快路径 %d",
                wake, rej, asr, empty, ttsAvg, fast);
    }

    public static void reset(Context ctx) {
        if (ctx == null) return;
        synchronized (VoiceMetrics.class) {
            try {
                prefs(ctx).edit().clear().apply();
            } catch (Throwable ignored) {
            }
        }
    }
}
