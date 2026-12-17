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
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.speech.RecognitionListener;
import android.speech.RecognitionService;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.UUID;

/**
 * 语音交互控制器：
 * - ASR：优先使用系统内置流式语音识别（HyperOS 自带 com.xiaomi.mibrain.speech），实时吐出中间识别字。
 * - TTS：使用系统默认语音引擎（小米 TTS），按句流式播报，带 AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK 音频焦点与一键打断。
 */
public final class AssistantVoiceController {
    public interface Listener {
        void onListeningStateChanged(boolean listening, String statusHint);
        void onPartialTranscript(String text);
        void onFinalTranscript(String text);
        void onRecognitionError(String message);
        void onSpeakingChanged(boolean speaking);
    }

    private final Context context;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Listener listener;
    private final AudioManager audioManager;
    private SpeechRecognizer recognizer;
    private TextToSpeech tts;
    private AudioFocusRequest focusRequest;
    private boolean ttsReady;
    private boolean listening;
    private boolean muted;
    private boolean destroyed;
    private String lastPartial = "";
    private int spokenCursor = 0;

    public AssistantVoiceController(Context context, Listener listener) {
        this.context = context.getApplicationContext();
        this.listener = listener;
        this.audioManager = (AudioManager) this.context.getSystemService(Context.AUDIO_SERVICE);
        this.muted = AssistantStatusHelper.isTtsMuted(this.context);
        initTts();
    }

    private void initTts() {
        try {
            tts = new TextToSpeech(context, status -> {
                if (destroyed) return;
                ttsReady = (status == TextToSpeech.SUCCESS);
                if (ttsReady && tts != null) {
                    int lang = tts.setLanguage(Locale.SIMPLIFIED_CHINESE);
                    if (lang == TextToSpeech.LANG_MISSING_DATA || lang == TextToSpeech.LANG_NOT_SUPPORTED) {
                        tts.setLanguage(Locale.CHINESE);
                    }
                    tts.setSpeechRate(1.06f);
                    tts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
                        @Override
                        public void onStart(String utteranceId) {
                            main.post(() -> listener.onSpeakingChanged(true));
                        }

                        @Override
                        public void onDone(String utteranceId) {
                            main.post(() -> {
                                if (tts == null || !tts.isSpeaking()) {
                                    abandonAudioFocus();
                                    listener.onSpeakingChanged(false);
                                }
                            });
                        }

                        @Override
                        public void onError(String utteranceId) {
                            main.post(() -> {
                                abandonAudioFocus();
                                listener.onSpeakingChanged(false);
                            });
                        }
                    });
                }
            });
        } catch (Exception ignored) {
            ttsReady = false;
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
            if (!SpeechRecognizer.isRecognitionAvailable(context)) {
                listener.onRecognitionError("当前系统语音识别服务不可用，请直接打字提问。");
                return;
            }
            stopSpeaking();
            stopListeningInternal();
            lastPartial = "";
            try {
                ComponentName externalRecognizer = findExternalRecognitionService(context);
                recognizer = externalRecognizer != null
                        ? SpeechRecognizer.createSpeechRecognizer(context, externalRecognizer)
                        : SpeechRecognizer.createSpeechRecognizer(context);
                recognizer.setRecognitionListener(new RecognitionListener() {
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
                    public void onRmsChanged(float rmsdB) {}

                    @Override
                    public void onBufferReceived(byte[] buffer) {}

                    @Override
                    public void onEndOfSpeech() {
                        listener.onListeningStateChanged(true, "正在整理语音…");
                    }

                    @Override
                    public void onError(int error) {
                        listening = false;
                        listener.onListeningStateChanged(false, "");
                        if (!lastPartial.isBlank() && (error == SpeechRecognizer.ERROR_SPEECH_TIMEOUT
                                || error == SpeechRecognizer.ERROR_NO_MATCH)) {
                            String fallback = lastPartial.trim();
                            lastPartial = "";
                            listener.onFinalTranscript(fallback);
                            return;
                        }
                        if (error == SpeechRecognizer.ERROR_CLIENT || error == SpeechRecognizer.ERROR_NO_MATCH) {
                            listener.onRecognitionError("没听清，点一下麦克风再说一遍吧。");
                        } else if (error == SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS) {
                            listener.onRecognitionError("缺少麦克风权限，请先允许录音。");
                        } else if (error == SpeechRecognizer.ERROR_AUDIO) {
                            listener.onRecognitionError("麦克风当前被占用，请稍后再试或直接输入。");
                        } else {
                            listener.onRecognitionError("语音识别暂不可用（错误码 " + error + "），可直接打字。");
                        }
                    }

                    @Override
                    public void onResults(Bundle results) {
                        listening = false;
                        listener.onListeningStateChanged(false, "");
                        String text = extractBestResult(results);
                        if (text.isBlank()) text = lastPartial.trim();
                        lastPartial = "";
                        if (!text.isBlank()) {
                            listener.onFinalTranscript(text);
                        } else {
                            listener.onRecognitionError("没识别到内容，请再试一次。");
                        }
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
                recognizer.startListening(intent);
            } catch (Exception e) {
                listening = false;
                listener.onListeningStateChanged(false, "");
                listener.onRecognitionError("启动系统语音识别失败，请直接打字提问。");
            }
        });
    }

    public void stopListening() {
        main.post(() -> {
            if (recognizer != null && listening) {
                try {
                    recognizer.stopListening();
                } catch (Exception ignored) {
                    stopListeningInternal();
                }
            }
        });
    }

    private void stopListeningInternal() {
        listening = false;
        if (recognizer != null) {
            try { recognizer.cancel(); } catch (Exception ignored) {}
            try { recognizer.destroy(); } catch (Exception ignored) {}
            recognizer = null;
        }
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
                if (pkg.contains("mibrain") || pkg.contains("xiaomi") || pkg.contains("google")) {
                    return cn;
                }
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
        stopSpeaking();
    }

    /** 流式回复增量播报：遇到句末标点即送入 TTS 队列，降低首字延迟。 */
    public void feedStreamingReply(String fullText, boolean isFinal) {
        if (destroyed || muted || !ttsReady || tts == null || fullText == null) return;
        if (fullText.length() < spokenCursor) {
            // replace 事件重写了正文
            spokenCursor = 0;
            stopSpeaking();
        }
        String remaining = fullText.substring(spokenCursor);
        if (remaining.isBlank()) return;
        if (isFinal) {
            spokenCursor = fullText.length();
            enqueueSpeak(cleanForSpeech(remaining));
            return;
        }
        int cut = findLastSentenceBreak(remaining);
        if (cut > 0) {
            String segment = remaining.substring(0, cut);
            spokenCursor += cut;
            enqueueSpeak(cleanForSpeech(segment));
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

    private void enqueueSpeak(String text) {
        if (text.isEmpty() || tts == null || !ttsReady || muted) return;
        requestAudioFocus();
        var params = new Bundle();
        params.putInt(TextToSpeech.Engine.KEY_PARAM_STREAM, AudioManager.STREAM_MUSIC);
        tts.speak(text, TextToSpeech.QUEUE_ADD, params, "heart-" + UUID.randomUUID());
    }

    public void stopSpeaking() {
        if (tts != null) {
            try { tts.stop(); } catch (Exception ignored) {}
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
                            if (tts != null) tts.stop();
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
        stopListeningInternal();
        stopSpeaking();
        if (tts != null) {
            try { tts.shutdown(); } catch (Exception ignored) {}
            tts = null;
        }
    }
}
