package org.botheart.companion;

import android.os.Bundle;
import android.service.voice.VoiceInteractionService;
import android.service.voice.VoiceInteractionSession;
import android.util.Log;

/** 系统默认数字助理服务（接管电源键长按 / 底部斜滑 / 蓝牙耳机助理按键 / 离线唤醒词零阻断拉起）。 */
public final class HeartAssistantService extends VoiceInteractionService {
    private static final String TAG = "BotHeartAssistSvc";
    private static volatile HeartAssistantService activeInstance;

    public static boolean isServiceReady() {
        return activeInstance != null;
    }

    /**
     * 通过系统特权 VoiceInteractionService.showSession 拉起「心」悬浮窗：
     * 100% 绕过 Android 14/15 后台拉起 Activity（BAL）与 HyperOS「后台弹出界面」静默拦截。
     */
    public static boolean tryShowSession(boolean fromWakeWord) {
        HeartAssistantService svc = activeInstance;
        if (svc == null) return false;
        try {
            Bundle args = new Bundle();
            args.putBoolean(HeartAssistantActivity.EXTRA_FROM_WAKE_WORD, fromWakeWord);
            svc.showSession(
                    args,
                    VoiceInteractionSession.SHOW_WITH_ASSIST | VoiceInteractionSession.SHOW_WITH_SCREENSHOT
            );
            return true;
        } catch (Throwable t) {
            Log.w(TAG, "showSession failed: " + t.getMessage());
            return false;
        }
    }

    @Override
    public void onReady() {
        super.onReady();
        activeInstance = this;
        // 系统激活 BotHeart 为默认助理时，顺带拉起已开启的离线语音唤醒并同步应用索引
        WakeWordService.startIfReady(getApplicationContext());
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

    @Override
    public void onShutdown() {
        if (activeInstance == this) {
            activeInstance = null;
        }
        super.onShutdown();
    }
}
