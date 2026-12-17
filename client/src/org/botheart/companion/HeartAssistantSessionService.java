package org.botheart.companion;

import android.os.Bundle;
import android.service.voice.VoiceInteractionSession;
import android.service.voice.VoiceInteractionSessionService;

/** 系统助理会话工厂：每次唤起返回 HeartAssistantSession 实例。 */
public final class HeartAssistantSessionService extends VoiceInteractionSessionService {
    @Override
    public VoiceInteractionSession onNewSession(Bundle args) {
        return new HeartAssistantSession(this);
    }
}
