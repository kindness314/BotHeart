package org.botheart.companion;

import android.service.voice.VoiceInteractionService;

/** 系统默认数字助理服务（接管电源键长按 / 底部斜滑 / 蓝牙耳机助理按键）。 */
public final class HeartAssistantService extends VoiceInteractionService {
    @Override
    public void onReady() {
        super.onReady();
        // 系统激活 BotHeart 为默认助理时，后台同步一次本机已装应用索引与控机能力（使用短生命周期守护线程避免线程池泄漏）
        var syncThread = new Thread(() -> {
            try {
                ChatConnection conn = ChatConnection.load(getApplicationContext());
                if (conn != null) {
                    InstalledAppIndex.syncCapabilitiesAsync(getApplicationContext(), conn, true);
                }
            } catch (Exception ignored) {
            }
        }, "heart-assistant-sync");
        syncThread.setDaemon(true);
        syncThread.start();
    }
}
