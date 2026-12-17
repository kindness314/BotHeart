package org.botheart.companion;

import android.service.voice.VoiceInteractionService;
import java.util.concurrent.Executors;

/** 系统默认数字助理服务（接管电源键长按 / 底部斜滑 / 蓝牙耳机助理按键）。 */
public final class HeartAssistantService extends VoiceInteractionService {
    @Override
    public void onReady() {
        super.onReady();
        // 系统激活 BotHeart 为默认助理时，后台同步一次本机已装应用索引与控机能力
        Executors.newSingleThreadExecutor().execute(() -> {
            try {
                ChatConnection conn = ChatConnection.load(getApplicationContext());
                if (conn != null) {
                    InstalledAppIndex.syncCapabilitiesAsync(getApplicationContext(), conn, true);
                }
            } catch (Exception ignored) {
            }
        });
    }
}
