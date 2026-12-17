package org.botheart.companion;

import android.app.assist.AssistStructure;
import android.content.Context;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Color;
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
        boolean night = (getContext().getResources().getConfiguration().uiMode
                & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
        int themeRes = night
                ? android.R.style.Theme_Material_NoActionBar
                : android.R.style.Theme_Material_Light_NoActionBar;
        var themed = new ContextThemeWrapper(getContext(), themeRes);
        overlayView = new AssistantOverlayView(themed, new AssistantOverlayView.HostCallbacks() {
            @Override
            public void onDismissRequested() {
                hide();
            }

            @Override
            public void onRequestCameraSnap() {
                hide();
                var snap = new android.content.Intent(getContext(), HeartAssistantActivity.class)
                        .putExtra(HeartAssistantActivity.EXTRA_SNAP_CAMERA, true)
                        .addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK | android.content.Intent.FLAG_ACTIVITY_CLEAR_TOP);
                getContext().startActivity(snap);
            }
        });
        return overlayView;
    }

    @Override
    public void onShow(Bundle args, int showFlags) {
        super.onShow(args, showFlags);
        var dialog = getWindow();
        if (dialog != null && dialog.getWindow() != null) {
            var w = dialog.getWindow();
            w.setDecorFitsSystemWindows(false);
            w.setStatusBarColor(Color.TRANSPARENT);
            w.setNavigationBarColor(Color.TRANSPARENT);
            w.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
            WindowManager.LayoutParams attrs = w.getAttributes();
            attrs.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS;
            WindowManager wm = getContext().getSystemService(WindowManager.class);
            if (wm != null && wm.isCrossWindowBlurEnabled()) {
                w.addFlags(WindowManager.LayoutParams.FLAG_BLUR_BEHIND);
                attrs.setBlurBehindRadius(24);
            }
            w.setAttributes(attrs);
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
