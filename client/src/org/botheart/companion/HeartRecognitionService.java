package org.botheart.companion;

import android.content.Intent;
import android.speech.RecognitionService;

/**
 * Android VoiceInteractionServiceInfo 要求声明非空的 android:recognitionService 才会将
 * HeartAssistantService 激活为系统默认 VoiceInteractionService。
 * 实际流式语音转写由 AssistantVoiceController 调用系统语音识别引擎完成。
 */
public final class HeartRecognitionService extends RecognitionService {
    @Override
    protected void onStartListening(Intent recognizerIntent, Callback listener) {
        try {
            listener.readyForSpeech(null);
        } catch (Exception ignored) {
        }
    }

    @Override
    protected void onCancel(Callback listener) {}

    @Override
    protected void onStopListening(Callback listener) {}
}
