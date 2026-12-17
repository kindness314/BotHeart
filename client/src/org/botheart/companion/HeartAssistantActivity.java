package org.botheart.companion;

import android.app.Activity;
import android.graphics.Color;
import android.os.Bundle;
import android.view.WindowManager;

/**
 * 透明半屏「心」助理 Activity：承接 ACTION_ASSIST、快捷磁贴与设置页「立即试唤」入口。
 */
public final class HeartAssistantActivity extends Activity {
    private AssistantOverlayView overlayView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        var w = getWindow();
        if (w != null) {
            w.setStatusBarColor(Color.TRANSPARENT);
            w.setNavigationBarColor(Color.TRANSPARENT);
            w.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
        }
        overlayView = new AssistantOverlayView(this, new AssistantOverlayView.HostCallbacks() {
            @Override
            public void onDismissRequested() {
                finish();
            }
        });
        setContentView(overlayView);
        overlayView.onSessionShown(true);
    }

    @Override
    protected void onStop() {
        if (overlayView != null) {
            overlayView.onSessionHidden();
        }
        super.onStop();
    }

    @Override
    protected void onDestroy() {
        if (overlayView != null) {
            overlayView.destroy();
            overlayView = null;
        }
        super.onDestroy();
    }
}
