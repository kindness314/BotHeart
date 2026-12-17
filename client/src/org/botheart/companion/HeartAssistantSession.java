package org.botheart.companion;

import android.app.assist.AssistStructure;
import android.content.Context;
import android.graphics.Bitmap;
import android.os.Bundle;
import android.service.voice.VoiceInteractionSession;
import android.view.ContextThemeWrapper;
import android.view.View;
import android.view.WindowManager;

/**
 * 系统级数字助理会话：在任意 App 上方弹出半屏「心」语音/识屏浮层。
 * 接收系统原生 AssistStructure 与 Bitmap 截图（无需无障碍服务），由用户主动选择是否附带。
 */
public final class HeartAssistantSession extends VoiceInteractionSession {
    private AssistantOverlayView overlayView;

    public HeartAssistantSession(Context context) {
        super(context);
    }

    @Override
    public View onCreateContentView() {
        var themed = new ContextThemeWrapper(getContext(), android.R.style.Theme_Material_NoActionBar);
        overlayView = new AssistantOverlayView(themed, new AssistantOverlayView.HostCallbacks() {
            @Override
            public void onDismissRequested() {
                hide();
            }
        });
        return overlayView;
    }

    @Override
    public void onShow(Bundle args, int showFlags) {
        super.onShow(args, showFlags);
        var dialog = getWindow();
        if (dialog != null && dialog.getWindow() != null) {
            dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
        }
        if (overlayView != null) {
            overlayView.onSessionShown(true);
        }
    }

    @Override
    public void onHandleAssist(AssistState state) {
        super.onHandleAssist(state);
        if (overlayView == null || state == null) return;
        AssistStructure structure = state.getAssistStructure();
        if (structure != null) {
            var extracted = ScreenContextExtractor.extract(getContext(), structure);
            overlayView.setCapturedScreen(extracted);
        }
    }

    @Override
    public void onHandleScreenshot(Bitmap screenshot) {
        super.onHandleScreenshot(screenshot);
        if (overlayView != null && screenshot != null) {
            overlayView.setCapturedScreenshot(screenshot);
        }
    }

    @Override
    public void onHide() {
        if (overlayView != null) {
            overlayView.onSessionHidden();
        }
        super.onHide();
    }

    @Override
    public void onDestroy() {
        if (overlayView != null) {
            overlayView.destroy();
            overlayView = null;
        }
        super.onDestroy();
    }
}
