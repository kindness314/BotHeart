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
import android.view.WindowInsetsController;
import android.view.WindowManager;

/**
 * 系统级数字助理会话：在任意 App 上方弹出半屏「心」语音/识屏浮层。
 * 接收系统原生 AssistStructure 与 Bitmap 截图（无需无障碍服务），由用户主动选择是否附带。
 */
public final class HeartAssistantSession extends VoiceInteractionSession {
    private AssistantOverlayView overlayView;
    private boolean lastNightMode;

    public HeartAssistantSession(Context context) {
        super(context);
    }

    private boolean isNightMode() {
        return (getContext().getResources().getConfiguration().uiMode
                & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
    }

    private AssistantOverlayView createOverlayView(boolean night) {
        lastNightMode = night;
        int themeRes = night
                ? android.R.style.Theme_Material_NoActionBar
                : android.R.style.Theme_Material_Light_NoActionBar;
        var themed = new ContextThemeWrapper(getContext(), themeRes);
        return new AssistantOverlayView(themed, new AssistantOverlayView.HostCallbacks() {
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

            @Override
            public void onRequestUnlock(Runnable onUnlocked) {
                // R2-P0-2：系统 VoiceInteractionSession 无 Activity 上下文，先收起并转交 Activity 发起系统解锁，绝不递归
                hide();
                var unlock = new android.content.Intent(getContext(), HeartAssistantActivity.class)
                        .putExtra(HeartAssistantActivity.EXTRA_REQUEST_UNLOCK, true)
                        .addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK | android.content.Intent.FLAG_ACTIVITY_CLEAR_TOP);
                getContext().startActivity(unlock);
            }
        });
    }

    @Override
    public View onCreateContentView() {
        overlayView = createOverlayView(isNightMode());
        return overlayView;
    }

    @Override
    public void onShow(Bundle args, int showFlags) {
        super.onShow(args, showFlags);
        boolean night = isNightMode();
        // P1-9：系统昼夜切换后重建缓存浮层，保证浅/深极性始终与系统一致
        if (overlayView == null || night != lastNightMode) {
            if (overlayView != null) {
                overlayView.destroy();
            }
            overlayView = createOverlayView(night);
            setContentView(overlayView);
        }
        var dialog = getWindow();
        if (dialog != null && dialog.getWindow() != null) {
            var w = dialog.getWindow();
            w.setDecorFitsSystemWindows(false);
            w.clearFlags(WindowManager.LayoutParams.FLAG_TRANSLUCENT_STATUS
                    | WindowManager.LayoutParams.FLAG_TRANSLUCENT_NAVIGATION);
            w.addFlags(WindowManager.LayoutParams.FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS);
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
            w.getDecorView();
            WindowInsetsController ctrl = w.getInsetsController();
            if (ctrl != null) {
                int mask = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                        | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
                ctrl.setSystemBarsAppearance(night ? 0 : mask, mask);
            }
        }
        if (overlayView != null) {
            boolean fromWakeWord = args != null && args.getBoolean(HeartAssistantActivity.EXTRA_FROM_WAKE_WORD, false);
            overlayView.onSessionShown(true, fromWakeWord);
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
