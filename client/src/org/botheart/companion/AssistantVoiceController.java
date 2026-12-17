package org.botheart.companion;

import android.Manifest;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.media.MediaPlayer;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.speech.RecognitionListener;
import android.speech.RecognitionService;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.util.Base64;
import android.util.Log;
import java.io.File;
import java.io.FileOutputStream;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONObject;

/**
 * 语音交互控制器（v0.7.0 升级）：
 * - ASR：主路径为本机高敏 Sherpa-ONNX 流式中文识别（LocalStreamingAsr，含硬件 AGC/降噪 + 实时声波 RMS），
 *   彻底摆脱小米 MiBrain AsrService 的 40010008/50010004 报错与误截断；仅在本机模型不可用时回退系统识别。
 * - TTS：主路径走云端自然神经语音（POST /companion/v1/tts，兼容未来自建定制 CV 模型），
 *   离线或云端暂不可用时自动降级到本机 TTS（pitch=0.92, rate=0.96 贴合「心」声线）。
 * - 播报完毕触发 onPlaybackAllDone()，支撑免按键连续多轮对话（Auto-Continue）。
 */
public final class AssistantVoiceController {
    public interface Listener {
        void onListeningStateChanged(boolean listening, String statusHint);
        void onRmsLevel(float level);
        void onPartialTranscript(String text);
        void onFinalTranscript(String text);
        void onRecognitionError(String message);
        void onSpeakingChanged(boolean speaking);
        void onPlaybackAllDone();
    }

    private static final String TAG = "BotHeartVoice";

    private final Context context;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Listener listener;
    private final AudioManager audioManager;
    private final ExecutorService ttsSynthExecutor = Executors.newFixedThreadPool(2);
    private final ExecutorService ttsPlayExecutor = Executors.newSingleThreadExecutor();
    private final AtomicInteger speechGen = new AtomicInteger(0);
    private final AtomicInteger pendingSentences = new AtomicInteger(0);
    private final AtomicBoolean replyFinalized = new AtomicBoolean(false);
    private final AtomicReference<MediaPlayer> activePlayer = new AtomicReference<>(null);
    private volatile ChatConnection connection;
    private volatile boolean cloudTtsDisabledThisSession = false;

    private SpeechRecognizer fallbackRecognizer;
    private TextToSpeech localTts;
    private AudioFocusRequest focusRequest;
    private boolean localTtsReady;
    private boolean listening;
    private boolean usingLocalAsr;
    private boolean muted;
    private boolean destroyed;
    private String lastPartial = "";
    private int spokenCursor = 0;

    public AssistantVoiceController(Context context, Listener listener) {
        this.context = context.getApplicationContext();
        this.listener = listener;
        this.audioManager = (AudioManager) this.context.getSystemService(Context.AUDIO_SERVICE);
        this.muted = AssistantStatusHelper.isTtsMuted(this.context);
        LocalStreamingAsr.warmupAsync(this.context);
        initLocalTts();
    }

    public void setConnection(ChatConnection conn) {
        this.connection = conn;
    }

    private void initLocalTts() {
        try {
            localTts = new TextToSpeech(context, status -> {
                if (destroyed) return;
                localTtsReady = (status == TextToSpeech.SUCCESS);
                if (localTtsReady && localTts != null) {
                    int lang = localTts.setLanguage(Locale.SIMPLIFIED_CHINESE);
                    if (lang == TextToSpeech.LANG_MISSING_DATA || lang == TextToSpeech.LANG_NOT_SUPPORTED) {
                        localTts.setLanguage(Locale.CHINESE);
                    }
                    // 贴合「心」自述声线：中低清亮、语速略慢不急促
                    localTts.setPitch(0.92f);
                    localTts.setSpeechRate(0.96f);
                    localTts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
                        @Override
                        public void onStart(String utteranceId) {
                            main.post(() -> listener.onSpeakingChanged(true));
                        }

                        @Override
                        public void onDone(String utteranceId) {
                            onOneSentenceFinished(speechGen.get());
                        }

                        @Override
                        public void onError(String utteranceId) {
                            onOneSentenceFinished(speechGen.get());
                        }
                    });
                }
            });
        } catch (Exception ignored) {
            localTtsReady = false;
        }
    }

    public boolean isMuted() {
        return muted;
    }

    public void setMuted(boolean mute) {
        this.muted = mute;
        AssistantStatusHelper.setTtsMuted(context, mute);
        if (mute) stopSpeaking();
    }

    public boolean isListening() {
        return listening;
    }

    public void startListening() {
        main.post(() -> {
            if (destroyed) return;
            if (context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                listener.onRecognitionError("请先在系统设置或 BotHeart 聊天页授予麦克风权限。");
                return;
            }
            stopSpeaking();
            stopListeningInternal(true);
            lastPartial = "";

            if (LocalStreamingAsr.isAvailable(context)) {
                usingLocalAsr = true;
                listening = true;
                listener.onListeningStateChanged(true, "准备聆听…");
                LocalStreamingAsr.start(context, new LocalStreamingAsr.Callback() {
                    @Override
                    public void onReady() {
                        if (destroyed || !listening) return;
                        listener.onListeningStateChanged(true, "正在聆听… 直接说话就好");
                    }

                    @Override
                    public void onRmsLevel(float level) {
                        if (!destroyed) listener.onRmsLevel(level);
                    }

                    @Override
                    public void onPartial(String text) {
                        if (destroyed) return;
                        lastPartial = text;
                        listener.onListeningStateChanged(true, "识别中…");
                        listener.onPartialTranscript(text);
                    }

                    @Override
                    public void onFinal(String text) {
                        listening = false;
                        usingLocalAsr = false;
                        lastPartial = "";
                        listener.onRmsLevel(0f);
                        listener.onListeningStateChanged(false, "");
                        listener.onFinalTranscript(text);
                    }

                    @Override
                    public void onError(String message) {
                        listening = false;
                        usingLocalAsr = false;
                        listener.onRmsLevel(0f);
                        listener.onListeningStateChanged(false, "");
                        listener.onRecognitionError(message);
                    }
                });
                return;
            }

            // 降级路径：系统外部语音识别
            startFallbackSystemAsr();
        });
    }

    private void startFallbackSystemAsr() {
        if (!SpeechRecognizer.isRecognitionAvailable(context)) {
            listener.onRecognitionError("当前语音识别服务不可用，请直接打字提问。");
            return;
        }
        usingLocalAsr = false;
        try {
            ComponentName external = findExternalRecognitionService(context);
            fallbackRecognizer = external != null
                    ? SpeechRecognizer.createSpeechRecognizer(context, external)
                    : SpeechRecognizer.createSpeechRecognizer(context);
            fallbackRecognizer.setRecognitionListener(new RecognitionListener() {
                @Override
                public void onReadyForSpeech(Bundle params) {
                    listening = true;
                    listener.onListeningStateChanged(true, "正在聆听…");
                }

                @Override
                public void onBeginningOfSpeech() {
                    listener.onListeningStateChanged(true, "识别中…");
                }

                @Override
                public void onRmsChanged(float rmsdB) {
                    float norm = Math.max(0f, Math.min(1f, (rmsdB + 2f) / 12f));
                    listener.onRmsLevel(norm);
                }

                @Override
                public void onBufferReceived(byte[] buffer) {}

                @Override
                public void onEndOfSpeech() {
                    listener.onListeningStateChanged(true, "正在整理语音…");
                }

                @Override
                public void onError(int error) {
                    listening = false;
                    listener.onRmsLevel(0f);
                    listener.onListeningStateChanged(false, "");
                    if (!lastPartial.isBlank() && (error == SpeechRecognizer.ERROR_SPEECH_TIMEOUT
                            || error == SpeechRecognizer.ERROR_NO_MATCH)) {
                        String fb = lastPartial.trim();
                        lastPartial = "";
                        listener.onFinalTranscript(fb);
                        return;
                    }
                    listener.onRecognitionError("没听清，点一下麦克风再说一遍吧。");
                }

                @Override
                public void onResults(Bundle results) {
                    listening = false;
                    listener.onRmsLevel(0f);
                    listener.onListeningStateChanged(false, "");
                    String text = extractBestResult(results);
                    if (text.isBlank()) text = lastPartial.trim();
                    lastPartial = "";
                    if (!text.isBlank()) listener.onFinalTranscript(text);
                    else listener.onRecognitionError("没识别到内容，请再试一次。");
                }

                @Override
                public void onPartialResults(Bundle partialResults) {
                    String text = extractBestResult(partialResults);
                    if (!text.isBlank()) {
                        lastPartial = text;
                        listener.onPartialTranscript(text);
                    }
                }

                @Override
                public void onEvent(int eventType, Bundle params) {}
            });
            var intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, "zh-CN");
            intent.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true);
            intent.putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1);
            intent.putExtra(RecognizerIntent.EXTRA_CALLING_PACKAGE, context.getPackageName());
            listening = true;
            listener.onListeningStateChanged(true, "准备聆听…");
            fallbackRecognizer.startListening(intent);
        } catch (Exception e) {
            listening = false;
            listener.onListeningStateChanged(false, "");
            listener.onRecognitionError("启动语音识别失败，请直接打字提问。");
        }
    }

    public void stopListening() {
        main.post(() -> {
            if (!listening) return;
            if (usingLocalAsr) {
                LocalStreamingAsr.stop(false);
            } else if (fallbackRecognizer != null) {
                try {
                    fallbackRecognizer.stopListening();
                } catch (Exception ignored) {
                    stopListeningInternal(true);
                }
            }
        });
    }

    private void stopListeningInternal(boolean cancel) {
        listening = false;
        if (usingLocalAsr) {
            usingLocalAsr = false;
            LocalStreamingAsr.stop(cancel);
        }
        if (fallbackRecognizer != null) {
            try { fallbackRecognizer.cancel(); } catch (Exception ignored) {}
            try { fallbackRecognizer.destroy(); } catch (Exception ignored) {}
            fallbackRecognizer = null;
        }
        listener.onRmsLevel(0f);
    }

    private static ComponentName findExternalRecognitionService(Context ctx) {
        try {
            PackageManager pm = ctx.getPackageManager();
            List<ResolveInfo> services = pm.queryIntentServices(
                    new Intent(RecognitionService.SERVICE_INTERFACE), 0);
            String selfPkg = ctx.getPackageName();
            ComponentName fallback = null;
            for (ResolveInfo ri : services) {
                if (ri == null || ri.serviceInfo == null) continue;
                String pkg = ri.serviceInfo.packageName;
                if (pkg == null || pkg.equals(selfPkg)) continue;
                var cn = new ComponentName(pkg, ri.serviceInfo.name);
                if (pkg.contains("mibrain") || pkg.contains("xiaomi") || pkg.contains("google")) return cn;
                if (fallback == null) fallback = cn;
            }
            return fallback;
        } catch (Exception ignored) {
            return null;
        }
    }

    private static String extractBestResult(Bundle bundle) {
        if (bundle == null) return "";
        ArrayList<String> list = bundle.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
        if (list == null || list.isEmpty()) return "";
        String first = list.get(0);
        return first == null ? "" : first.trim();
    }

    public void resetStreamingSpeech() {
        spokenCursor = 0;
        replyFinalized.set(false);
        pendingSentences.set(0);
        stopSpeaking();
    }

    /** 流式回复增量播报：按句送入云端自然神经语音（失败自动回退本机 TTS）。 */
    public void feedStreamingReply(String fullText, boolean isFinal) {
        if (destroyed || fullText == null) return;
        if (muted) {
            if (isFinal) main.post(listener::onPlaybackAllDone);
            return;
        }
        if (fullText.length() < spokenCursor) {
            spokenCursor = 0;
            stopSpeaking();
        }
        int gen = speechGen.get();
        String remaining = fullText.substring(spokenCursor);
        if (isFinal) {
            replyFinalized.set(true);
            String cleaned = cleanForSpeech(remaining);
            spokenCursor = fullText.length();
            if (!cleaned.isEmpty()) {
                enqueueSentence(cleaned, gen);
            } else if (pendingSentences.get() <= 0) {
                main.post(listener::onPlaybackAllDone);
            }
            return;
        }
        if (remaining.isBlank()) return;
        int cut = findLastSentenceBreak(remaining);
        if (cut > 0) {
            String segment = cleanForSpeech(remaining.substring(0, cut));
            spokenCursor += cut;
            if (!segment.isEmpty()) {
                enqueueSentence(segment, gen);
            }
        }
    }

    private void enqueueSentence(String sentence, int gen) {
        if (sentence.isEmpty() || destroyed || muted) return;
        pendingSentences.incrementAndGet();
        // 预合成流水线：在后台并发提前合成下一句音频，播放线程按顺序无缝接播，消除句间 1 秒停顿
        Future<File> prefetched = ttsSynthExecutor.submit(() -> synthesizeCloudToTempFile(sentence, gen));
        ttsPlayExecutor.execute(() -> {
            File tmp = null;
            try {
                if (destroyed || muted || gen != speechGen.get()) {
                    if (prefetched.isDone() && !prefetched.isCancelled()) {
                        try {
                            File stale = prefetched.get();
                            if (stale != null) {
                                //noinspection ResultOfMethodCallIgnored
                                stale.delete();
                            }
                        } catch (Throwable ignored) {
                        }
                    } else {
                        prefetched.cancel(true);
                    }
                    pendingSentences.decrementAndGet();
                    return;
                }
                tmp = prefetched.get(16, TimeUnit.SECONDS);
                if (tmp != null && gen == speechGen.get() && !destroyed && !muted) {
                    if (playTempFileSync(tmp, gen)) {
                        onOneSentenceFinished(gen);
                        return;
                    }
                }
            } catch (Throwable t) {
                Log.w(TAG, "Prefetched TTS playback wait failed: " + t.getMessage());
            } finally {
                if (tmp != null) {
                    //noinspection ResultOfMethodCallIgnored
                    tmp.delete();
                }
            }
            if (gen != speechGen.get() || destroyed || muted) {
                pendingSentences.decrementAndGet();
                return;
            }
            speakLocalFallback(sentence, gen);
        });
    }

    private File synthesizeCloudToTempFile(String sentence, int gen) {
        ChatConnection conn = this.connection;
        if (conn == null || cloudTtsDisabledThisSession || destroyed || muted || gen != speechGen.get()) {
            return null;
        }
        try {
            JSONObject resp = conn.call("POST", "tts", new JSONObject().put("text", sentence));
            if (destroyed || muted || gen != speechGen.get()) return null;
            String b64 = resp.optString("data", "");
            if (b64.isEmpty()) return null;
            byte[] audioBytes = Base64.decode(b64, Base64.DEFAULT);
            File tmp = File.createTempFile("heart_tts_", ".mp3", context.getCacheDir());
            try (var fos = new FileOutputStream(tmp)) {
                fos.write(audioBytes);
            }
            if (destroyed || muted || gen != speechGen.get()) {
                //noinspection ResultOfMethodCallIgnored
                tmp.delete();
                return null;
            }
            return tmp;
        } catch (ChatConnection.Failure f) {
            if (f.code == 404 || f.code == 503) {
                cloudTtsDisabledThisSession = true;
            }
            Log.w(TAG, "Cloud TTS failed (HTTP " + f.code + "), falling back to local TTS");
            return null;
        } catch (Throwable t) {
            Log.w(TAG, "Cloud TTS error, falling back to local TTS: " + t.getMessage());
            return null;
        }
    }

    private boolean playTempFileSync(File tmp, int gen) {
        MediaPlayer mp = null;
        try {
            if (gen != speechGen.get() || destroyed || muted) return false;
            requestAudioFocus();
            mp = new MediaPlayer();
            mp.setAudioAttributes(new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_ASSISTANT)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build());
            mp.setDataSource(tmp.getAbsolutePath());
            mp.prepare();
            if (gen != speechGen.get() || destroyed || muted) return false;
            var latch = new CountDownLatch(1);
            mp.setOnCompletionListener(p -> latch.countDown());
            mp.setOnErrorListener((p, what, extra) -> {
                latch.countDown();
                return true;
            });
            activePlayer.set(mp);
            main.post(() -> listener.onSpeakingChanged(true));
            mp.start();
            latch.await(25, TimeUnit.SECONDS);
            return true;
        } catch (Throwable t) {
            Log.w(TAG, "MediaPlayer playback failed: " + t.getMessage());
            return false;
        } finally {
            activePlayer.compareAndSet(mp, null);
            if (mp != null) {
                try { if (mp.isPlaying()) mp.stop(); } catch (Exception ignored) {}
                try { mp.release(); } catch (Exception ignored) {}
            }
        }
    }

    private void speakLocalFallback(String text, int gen) {
        if (!localTtsReady || localTts == null || gen != speechGen.get() || muted) {
            onOneSentenceFinished(gen);
            return;
        }
        requestAudioFocus();
        var params = new Bundle();
        params.putInt(TextToSpeech.Engine.KEY_PARAM_STREAM, AudioManager.STREAM_MUSIC);
        localTts.speak(text, TextToSpeech.QUEUE_ADD, params, "heart-" + UUID.randomUUID());
    }

    private void onOneSentenceFinished(int gen) {
        int remain = pendingSentences.decrementAndGet();
        if (remain < 0) pendingSentences.set(0);
        if (gen == speechGen.get() && remain <= 0 && replyFinalized.get()) {
            main.post(() -> {
                if (gen == speechGen.get() && !destroyed) {
                    abandonAudioFocus();
                    listener.onSpeakingChanged(false);
                    listener.onPlaybackAllDone();
                }
            });
        }
    }

    private static int findLastSentenceBreak(String text) {
        int last = -1;
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c == '。' || c == '！' || c == '？' || c == '!' || c == '?' || c == '\n') {
                last = i + 1;
            }
        }
        return last >= 6 ? last : -1;
    }

    private static String cleanForSpeech(String raw) {
        if (raw == null) return "";
        return raw.replaceAll("[*`#_~]", "")
                .replaceAll("https?://\\S+", "链接")
                .replaceAll("\\s+", " ")
                .trim();
    }

    public void stopSpeaking() {
        speechGen.incrementAndGet();
        pendingSentences.set(0);
        MediaPlayer mp = activePlayer.getAndSet(null);
        if (mp != null) {
            try { if (mp.isPlaying()) mp.stop(); } catch (Exception ignored) {}
            try { mp.release(); } catch (Exception ignored) {}
        }
        if (localTts != null) {
            try { localTts.stop(); } catch (Exception ignored) {}
        }
        abandonAudioFocus();
        main.post(() -> listener.onSpeakingChanged(false));
    }

    private void requestAudioFocus() {
        if (audioManager == null) return;
        if (focusRequest == null) {
            focusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
                    .setAudioAttributes(new AudioAttributes.Builder()
                            .setUsage(AudioAttributes.USAGE_ASSISTANT)
                            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                            .build())
                    .setOnAudioFocusChangeListener(change -> {
                        if (change == AudioManager.AUDIOFOCUS_LOSS
                                || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) {
                            stopSpeaking();
                        }
                    })
                    .build();
        }
        try {
            audioManager.requestAudioFocus(focusRequest);
        } catch (Exception ignored) {
        }
    }

    private void abandonAudioFocus() {
        if (audioManager != null && focusRequest != null) {
            try { audioManager.abandonAudioFocusRequest(focusRequest); } catch (Exception ignored) {}
        }
    }

    public void destroy() {
        destroyed = true;
        stopListeningInternal(true);
        stopSpeaking();
        ttsSynthExecutor.shutdownNow();
        ttsPlayExecutor.shutdownNow();
        if (localTts != null) {
            try { localTts.shutdown(); } catch (Exception ignored) {}
            localTts = null;
        }
    }
}
