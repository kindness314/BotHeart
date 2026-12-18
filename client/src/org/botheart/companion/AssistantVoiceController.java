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
    private final AtomicReference<AtomicInteger> pendingCounter = new AtomicReference<>(new AtomicInteger(0));
    private final AtomicBoolean replyFinalized = new AtomicBoolean(false);
    private final AtomicReference<Future<File>> activePrefetchFuture = new AtomicReference<>(null);
    private final AtomicReference<CountDownLatch> activePlayLatch = new AtomicReference<>(null);
    private final AtomicReference<CountDownLatch> activeLocalLatch = new AtomicReference<>(null);
    private final AtomicReference<String> activeLocalUtteranceId = new AtomicReference<>(null);
    private volatile ChatConnection connection;
    private volatile boolean cloudTtsNotSupported = false;
    private volatile boolean cloudTtsStreamNotSupported = false;
    private volatile long cloudTtsCooldownUntilMs = 0L;

    private SpeechRecognizer fallbackRecognizer;
    private TextToSpeech localTts;
    private AudioFocusRequest focusRequest;
    private AudioFocusRequest listenFocusRequest;
    private volatile long turnStartedElapsedMs = 0L;
    private final AtomicBoolean firstAudioRecorded = new AtomicBoolean(false);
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
        cleanTtsCache(this.context);
        LocalStreamingAsr.warmupAsync(this.context);
        initLocalTts();
    }

    public static void cleanTtsCache(Context ctx) {
        if (ctx == null) return;
        try {
            File dir = ctx.getApplicationContext().getCacheDir();
            if (dir == null || !dir.isDirectory()) return;
            File[] files = dir.listFiles((d, name) -> name.startsWith("heart_tts_") && name.endsWith(".mp3"));
            if (files != null) {
                for (File f : files) {
                    //noinspection ResultOfMethodCallIgnored
                    f.delete();
                }
            }
        } catch (Throwable ignored) {
        }
    }

    public void setConnection(ChatConnection conn) {
        this.connection = conn;
    }

    /** 标记本轮对话发出时间，供首次出声时计算端到端首音延迟（仅记数值）。 */
    public void markTurnStarted() {
        turnStartedElapsedMs = android.os.SystemClock.elapsedRealtime();
        firstAudioRecorded.set(false);
    }

    private void recordFirstAudioIfNeeded() {
        long start = turnStartedElapsedMs;
        if (start > 0L && firstAudioRecorded.compareAndSet(false, true)) {
            long latency = android.os.SystemClock.elapsedRealtime() - start;
            VoiceMetrics.recordFirstAudioLatency(context, latency);
        }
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
                            if (parseUtteranceGen(utteranceId) == speechGen.get()) {
                                recordFirstAudioIfNeeded();
                                main.post(() -> listener.onSpeakingChanged(true));
                            }
                        }

                        @Override
                        public void onDone(String utteranceId) {
                            releaseLocalLatchIfMatch(utteranceId);
                        }

                        @Override
                        public void onError(String utteranceId) {
                            releaseLocalLatchIfMatch(utteranceId);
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
        startListening(false);
    }

    public void startListening(boolean fromWakeWord) {
        main.post(() -> {
            if (destroyed) return;
            if (context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                listener.onRecognitionError("请先在系统设置或 BotHeart 聊天页授予麦克风权限。");
                return;
            }
            stopSpeaking();
            stopListeningInternal(true);
            requestListenAudioFocus();
            lastPartial = "";

            if (LocalStreamingAsr.isAvailableNonBlocking()) {
                usingLocalAsr = true;
                listening = true;
                listener.onListeningStateChanged(true, "准备聆听…");
                LocalStreamingAsr.start(context, fromWakeWord, new LocalStreamingAsr.Callback() {
                    @Override
                    public void onReady() {
                        if (destroyed || !listening) return;
                        listener.onListeningStateChanged(true, "聆听中…");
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
                        abandonListenAudioFocus();
                        lastPartial = "";
                        listener.onRmsLevel(0f);
                        listener.onListeningStateChanged(false, "");
                        listener.onFinalTranscript(text);
                    }

                    @Override
                    public void onError(String message) {
                        listening = false;
                        usingLocalAsr = false;
                        abandonListenAudioFocus();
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
                    abandonListenAudioFocus();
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
                    abandonListenAudioFocus();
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
        abandonListenAudioFocus();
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

    public void cancelListening() {
        main.post(() -> {
            stopListeningInternal(true);
            listener.onRmsLevel(0f);
            listener.onListeningStateChanged(false, "");
        });
    }

    public void resetStreamingSpeech() {
        spokenCursor = 0;
        replyFinalized.set(false);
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
        AtomicInteger counter = pendingCounter.get();
        String remaining = fullText.substring(spokenCursor);
        if (isFinal) {
            replyFinalized.set(true);
            String cleaned = cleanForSpeech(remaining);
            spokenCursor = fullText.length();
            if (!cleaned.isEmpty()) {
                enqueueChunked(cleaned, gen, counter);
            } else if (counter.get() <= 0) {
                main.post(listener::onPlaybackAllDone);
            }
            return;
        }
        if (remaining.isBlank()) return;
        int cut = findLastSentenceBreak(remaining, spokenCursor == 0);
        if (cut > 0) {
            String segment = cleanForSpeech(remaining.substring(0, cut));
            spokenCursor += cut;
            if (!segment.isEmpty()) {
                enqueueChunked(segment, gen, counter);
            }
        }
    }

    private void enqueueChunked(String text, int gen, AtomicInteger counter) {
        final int maxChunk = 260;
        int offset = 0;
        while (offset < text.length()) {
            int end = Math.min(text.length(), offset + maxChunk);
            String piece = text.substring(offset, end).trim();
            if (!piece.isEmpty()) {
                enqueueSentence(piece, gen, counter);
            }
            offset = end;
        }
    }

    private void enqueueSentence(String sentence, int gen, AtomicInteger counter) {
        if (sentence.isEmpty() || destroyed || muted || gen != speechGen.get()) return;
        counter.incrementAndGet();
        // 预合成流水线：在后台并发提前合成下一句音频，播放线程按顺序无缝接播，消除句间停顿
        Future<File> prefetched = ttsSynthExecutor.submit(() -> synthesizeCloudToTempFile(sentence, gen));
        ttsPlayExecutor.execute(() -> {
            File tmp = null;
            activePrefetchFuture.set(prefetched);
            try {
                if (destroyed || muted || gen != speechGen.get()) {
                    discardPrefetched(prefetched);
                    return;
                }
                tmp = prefetched.get(16, TimeUnit.SECONDS);
                if (tmp != null && gen == speechGen.get() && !destroyed && !muted) {
                    if (playTempFileSync(tmp, gen)) {
                        onOneSentenceFinished(gen, counter);
                        return;
                    }
                }
            } catch (Throwable t) {
                discardPrefetched(prefetched);
                Log.w(TAG, "Prefetched TTS playback wait failed: " + t.getMessage());
            } finally {
                activePrefetchFuture.compareAndSet(prefetched, null);
                if (tmp != null) {
                    //noinspection ResultOfMethodCallIgnored
                    tmp.delete();
                }
            }
            if (gen != speechGen.get() || destroyed || muted) {
                return;
            }
            speakLocalFallbackSync(sentence, gen, counter);
        });
    }

    private static void discardPrefetched(Future<File> prefetched) {
        if (prefetched == null) return;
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
    }

    private File synthesizeCloudToTempFile(String sentence, int gen) {
        ChatConnection conn = this.connection;
        if (conn == null || cloudTtsNotSupported || System.currentTimeMillis() < cloudTtsCooldownUntilMs
                || destroyed || muted || gen != speechGen.get()) {
            return null;
        }
        File tmp = null;
        try {
            tmp = File.createTempFile("heart_tts_", ".mp3", context.getCacheDir());
            boolean streamed = false;
            if (!cloudTtsStreamNotSupported) {
                try {
                    long written = conn.downloadBinaryPost(
                            "tts/stream", new JSONObject().put("text", sentence), tmp, 2 * 1024 * 1024);
                    streamed = written > 0L;
                } catch (ChatConnection.Failure f) {
                    if (f.code == 404) {
                        cloudTtsStreamNotSupported = true;
                    } else {
                        throw f;
                    }
                }
            }
            if (!streamed) {
                JSONObject resp = conn.call("POST", "tts", new JSONObject().put("text", sentence));
                if (destroyed || muted || gen != speechGen.get() || Thread.currentThread().isInterrupted()) {
                    //noinspection ResultOfMethodCallIgnored
                    tmp.delete();
                    return null;
                }
                String b64 = resp.optString("data", "");
                if (b64.isEmpty()) {
                    //noinspection ResultOfMethodCallIgnored
                    tmp.delete();
                    return null;
                }
                byte[] audioBytes = Base64.decode(b64, Base64.DEFAULT);
                try (var fos = new FileOutputStream(tmp)) {
                    fos.write(audioBytes);
                }
            }
            if (destroyed || muted || gen != speechGen.get() || Thread.currentThread().isInterrupted()) {
                //noinspection ResultOfMethodCallIgnored
                tmp.delete();
                return null;
            }
            return tmp;
        } catch (ChatConnection.Failure f) {
            if (tmp != null) {
                //noinspection ResultOfMethodCallIgnored
                tmp.delete();
            }
            if (f.code == 404) {
                cloudTtsNotSupported = true;
            } else if (f.code == 503 || f.code == 429) {
                cloudTtsCooldownUntilMs = System.currentTimeMillis() + 60_000L;
            }
            Log.w(TAG, "Cloud TTS failed (HTTP " + f.code + "), falling back to local TTS");
            return null;
        } catch (Throwable t) {
            if (tmp != null) {
                //noinspection ResultOfMethodCallIgnored
                tmp.delete();
            }
            Log.w(TAG, "Cloud TTS error, falling back to local TTS: " + t.getMessage());
            return null;
        }
    }

    private boolean playTempFileSync(File tmp, int gen) {
        MediaPlayer mp = null;
        CountDownLatch latch = null;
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
            latch = new CountDownLatch(1);
            final CountDownLatch playLatch = latch;
            final AtomicBoolean failed = new AtomicBoolean(false);
            mp.setOnCompletionListener(p -> playLatch.countDown());
            mp.setOnErrorListener((p, what, extra) -> {
                failed.set(true);
                playLatch.countDown();
                return true;
            });
            activePlayLatch.set(playLatch);
            // 若在绑定前刚好发生 stopSpeaking()，立刻退出避免死等 25s
            if (gen != speechGen.get() || destroyed || muted) {
                return false;
            }
            recordFirstAudioIfNeeded();
            main.post(() -> {
                if (gen == speechGen.get() && !destroyed) listener.onSpeakingChanged(true);
            });
            mp.start();
            boolean finished = playLatch.await(25, TimeUnit.SECONDS);
            return finished && !failed.get() && gen == speechGen.get() && !destroyed && !muted;
        } catch (Throwable t) {
            Log.w(TAG, "MediaPlayer playback failed: " + t.getMessage());
            return false;
        } finally {
            if (latch != null) activePlayLatch.compareAndSet(latch, null);
            if (mp != null) {
                try { if (mp.isPlaying()) mp.stop(); } catch (Exception ignored) {}
                try { mp.release(); } catch (Exception ignored) {}
            }
        }
    }

    private void speakLocalFallbackSync(String text, int gen, AtomicInteger counter) {
        if (!localTtsReady || localTts == null || gen != speechGen.get() || muted || destroyed) {
            onOneSentenceFinished(gen, counter);
            return;
        }
        CountDownLatch localLatch = new CountDownLatch(1);
        String uttId = "heart-" + gen + "-" + UUID.randomUUID();
        activeLocalUtteranceId.set(uttId);
        activeLocalLatch.set(localLatch);
        try {
            if (gen != speechGen.get() || muted || destroyed) return;
            requestAudioFocus();
            var params = new Bundle();
            params.putInt(TextToSpeech.Engine.KEY_PARAM_STREAM, AudioManager.STREAM_MUSIC);
            int rc = localTts.speak(text, TextToSpeech.QUEUE_FLUSH, params, uttId);
            if (rc == TextToSpeech.SUCCESS) {
                localLatch.await(25, TimeUnit.SECONDS);
            }
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        } finally {
            activeLocalUtteranceId.compareAndSet(uttId, null);
            activeLocalLatch.compareAndSet(localLatch, null);
            onOneSentenceFinished(gen, counter);
        }
    }

    private static int parseUtteranceGen(String utteranceId) {
        if (utteranceId == null || !utteranceId.startsWith("heart-")) return -1;
        int second = utteranceId.indexOf('-', 6);
        if (second <= 6) return -1;
        try {
            return Integer.parseInt(utteranceId.substring(6, second));
        } catch (NumberFormatException ignored) {
            return -1;
        }
    }

    private void releaseLocalLatchIfMatch(String utteranceId) {
        if (utteranceId == null || !utteranceId.equals(activeLocalUtteranceId.get())) return;
        CountDownLatch l = activeLocalLatch.getAndSet(null);
        if (l != null) l.countDown();
    }

    private void onOneSentenceFinished(int gen, AtomicInteger counter) {
        if (gen != speechGen.get()) return;
        int remain = counter.decrementAndGet();
        if (remain <= 0 && replyFinalized.get()) {
            main.post(() -> {
                if (gen == speechGen.get() && !destroyed) {
                    abandonAudioFocus();
                    listener.onSpeakingChanged(false);
                    listener.onPlaybackAllDone();
                }
            });
        }
    }

    private static int findLastSentenceBreak(String text, boolean isFirstSegment) {
        int last = -1;
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c == '。' || c == '！' || c == '？' || c == '!' || c == '?' || c == '\n') {
                last = i + 1;
            }
        }
        if (last >= (isFirstSegment ? 4 : 6)) return last;
        // 首句加速：当首句超过 14 字且出现逗号/分号停顿时先切出第一小句送入合成，降低首音等待
        if (isFirstSegment && text.length() >= 14) {
            for (int i = 6; i < text.length(); i++) {
                char c = text.charAt(i);
                if (c == '，' || c == ',' || c == '；' || c == ';') {
                    return i + 1;
                }
            }
        }
        return -1;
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
        pendingCounter.set(new AtomicInteger(0));
        // P0-6：同步取消正在等待的预合成 Future 并释放播放门闩，彻底消除 16s/25s 阻塞
        Future<File> pendingFuture = activePrefetchFuture.getAndSet(null);
        if (pendingFuture != null) discardPrefetched(pendingFuture);
        CountDownLatch playLatch = activePlayLatch.getAndSet(null);
        if (playLatch != null) playLatch.countDown();
        activeLocalUtteranceId.set(null);
        CountDownLatch localLatch = activeLocalLatch.getAndSet(null);
        if (localLatch != null) localLatch.countDown();
        if (localTts != null) {
            try { localTts.stop(); } catch (Exception ignored) {}
        }
        abandonAudioFocus();
        main.post(() -> listener.onSpeakingChanged(false));
    }

    private void requestListenAudioFocus() {
        if (audioManager == null) return;
        if (listenFocusRequest == null) {
            listenFocusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE)
                    .setAudioAttributes(new AudioAttributes.Builder()
                            .setUsage(AudioAttributes.USAGE_ASSISTANT)
                            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                            .build())
                    .setOnAudioFocusChangeListener(change -> {})
                    .build();
        }
        try {
            audioManager.requestAudioFocus(listenFocusRequest);
        } catch (Exception ignored) {
        }
    }

    private void abandonListenAudioFocus() {
        if (audioManager != null && listenFocusRequest != null) {
            try { audioManager.abandonAudioFocusRequest(listenFocusRequest); } catch (Exception ignored) {}
        }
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
        cleanTtsCache(context);
        if (localTts != null) {
            try { localTts.shutdown(); } catch (Exception ignored) {}
            localTts = null;
        }
    }
}
