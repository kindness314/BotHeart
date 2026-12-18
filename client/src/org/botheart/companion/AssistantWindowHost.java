package org.botheart.companion;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.res.Configuration;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.drawable.GradientDrawable;
import android.hardware.display.DisplayManager;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.text.TextUtils;
import android.util.Log;
import android.util.TypedValue;
import android.view.ContextThemeWrapper;
import android.view.Display;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

/**
 * 基于已授权 SYSTEM_ALERT_WINDOW（悬浮窗权限）的直接窗口宿主。
 *
 * 解决小米 HyperOS / Android 14+ 后台拉起 Activity（MIUIOP 10021 / BAL）被系统静默拦截的问题：
 * 亮屏解锁态下直接通过 TYPE_APPLICATION_OVERLAY 挂载 AssistantOverlayView，零 Activity 切换闪烁、
 * 不受后台弹出界面限制，并监听返回键与息屏广播自动清理，杜绝僵死浮层。
 */
public final class AssistantWindowHost {
    private static final String TAG = "BotHeartWinHost";
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final Object LOCK = new Object();

    private static WindowManager activeWm;
    private static FrameLayout activeRoot;
    private static AssistantOverlayView activeOverlay;
    private static BroadcastReceiver activeScreenOffReceiver;
    private static Context activeAppContext;
    private static WindowManager.LayoutParams activeFullLp;
    private static LinearLayout activePillView;
    private static TextView activePillLabel;
    private static boolean miniPillMode;
    private static Runnable activeEmergencyCallback;

    private AssistantWindowHost() {}

    public static boolean isShowing() {
        synchronized (LOCK) {
            return activeRoot != null && activeOverlay != null;
        }
    }

    /**
     * 尝试通过系统悬浮窗直接拉起「心」交互界面。
     * 仅在已授予悬浮窗权限且当前未锁屏时接管；锁屏态返回 false 交由 HeartAssistantActivity 处理。
     */
    public static boolean tryShow(Context context, boolean fromWakeWord) {
        if (context == null) return false;
        Context app = context.getApplicationContext();
        if (!Settings.canDrawOverlays(app)) return false;
        if (PhoneActionExecutor.isDeviceLocked(app)) return false;
        MAIN.post(() -> showOnMain(app, fromWakeWord));
        return true;
    }

    public static void dismiss() {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            dismissOnMain();
        } else {
            MAIN.post(AssistantWindowHost::dismissOnMain);
        }
    }

    /** 切换为顶部迷你执行胶囊（FLAG_NOT_FOCUSABLE，不遮挡目标应用也不拦截底层无障碍窗口），带红色一键急停。 */
    public static void enterMiniPillMode(String statusText, Runnable onEmergencyStop) {
        MAIN.post(() -> {
            synchronized (LOCK) {
                if (activeWm == null || activeRoot == null || activeOverlay == null || !activeRoot.isAttachedToWindow()) {
                    return;
                }
                activeEmergencyCallback = onEmergencyStop;
                float density = activeRoot.getResources().getDisplayMetrics().density;
                if (activePillView == null) {
                    activePillView = buildMiniPillView(activeRoot.getContext(), density);
                }
                if (activePillLabel != null) {
                    activePillLabel.setText(statusText == null || statusText.isBlank() ? "心正在执行操作…" : statusText);
                }
                activeOverlay.setVisibility(View.GONE);
                if (activePillView.getParent() == null) {
                    activeRoot.addView(activePillView, new FrameLayout.LayoutParams(
                            FrameLayout.LayoutParams.WRAP_CONTENT,
                            FrameLayout.LayoutParams.WRAP_CONTENT,
                            Gravity.TOP | Gravity.CENTER_HORIZONTAL));
                }
                activePillView.setVisibility(View.VISIBLE);
                int topMargin = Math.round(44 * density);
                WindowManager.LayoutParams pillLp = new WindowManager.LayoutParams(
                        WindowManager.LayoutParams.WRAP_CONTENT,
                        WindowManager.LayoutParams.WRAP_CONTENT,
                        WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                        WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                                | WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL
                                | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                        PixelFormat.TRANSLUCENT);
                pillLp.gravity = Gravity.TOP | Gravity.CENTER_HORIZONTAL;
                pillLp.y = topMargin;
                pillLp.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS;
                pillLp.setTitle("BotHeartTaskPill");
                try {
                    activeWm.updateViewLayout(activeRoot, pillLp);
                    miniPillMode = true;
                } catch (Throwable t) {
                    Log.w(TAG, "Failed to enter mini pill mode: " + t.getMessage());
                }
            }
        });
    }

    public static void updateMiniPillStatus(String statusText) {
        MAIN.post(() -> {
            synchronized (LOCK) {
                if (miniPillMode && activePillLabel != null && statusText != null && !statusText.isBlank()) {
                    activePillLabel.setText(statusText);
                }
            }
        });
    }

    /** 退出迷你执行胶囊，恢复半屏交互卡片（用于高危确认卡、人工接管 Takeover 或任务完成）。 */
    public static void exitMiniPillMode() {
        MAIN.post(() -> {
            synchronized (LOCK) {
                if (!miniPillMode) return;
                miniPillMode = false;
                if (activePillView != null) {
                    activePillView.setVisibility(View.GONE);
                }
                if (activeOverlay != null) {
                    activeOverlay.setVisibility(View.VISIBLE);
                }
                if (activeWm != null && activeRoot != null && activeFullLp != null && activeRoot.isAttachedToWindow()) {
                    try {
                        activeWm.updateViewLayout(activeRoot, activeFullLp);
                    } catch (Throwable t) {
                        Log.w(TAG, "Failed to exit mini pill mode: " + t.getMessage());
                    }
                }
            }
        });
    }

    private static LinearLayout buildMiniPillView(Context ctx, float density) {
        int dp8 = Math.round(8 * density);
        int dp12 = Math.round(12 * density);
        int dp16 = Math.round(16 * density);
        int dp48 = Math.round(48 * density);

        var pill = new LinearLayout(ctx);
        pill.setOrientation(LinearLayout.HORIZONTAL);
        pill.setGravity(Gravity.CENTER_VERTICAL);
        pill.setPadding(dp16, dp8, dp8, dp8);
        pill.setElevation(10 * density);
        var bg = new GradientDrawable();
        bg.setColor(Color.argb(235, 22, 24, 30));
        bg.setCornerRadius(28 * density);
        bg.setStroke(Math.max(1, Math.round(density)), Color.argb(72, 255, 255, 255));
        pill.setBackground(bg);

        var label = new TextView(ctx);
        label.setTextColor(Color.WHITE);
        label.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        label.setSingleLine(true);
        label.setEllipsize(TextUtils.TruncateAt.END);
        label.setMaxWidth(Math.round(210 * density));
        label.setText("心正在执行操作…");
        label.setOnClickListener(v -> exitMiniPillMode());
        pill.addView(label, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT));
        activePillLabel = label;

        var stopBtn = new TextView(ctx);
        stopBtn.setText("急停");
        stopBtn.setTextColor(Color.WHITE);
        stopBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f);
        stopBtn.setGravity(Gravity.CENTER);
        stopBtn.setMinWidth(dp48);
        stopBtn.setMinHeight(Math.round(36 * density));
        stopBtn.setPadding(dp12, dp8 / 2, dp12, dp8 / 2);
        var stopBg = new GradientDrawable();
        stopBg.setColor(Color.rgb(220, 38, 38));
        stopBg.setCornerRadius(20 * density);
        stopBtn.setBackground(stopBg);
        var stopLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        stopLp.setMarginStart(dp12);
        stopBtn.setOnClickListener(v -> {
            // 本地立即生效，绝不等待云端网络响应
            HeartAccessibilityService.triggerEmergencyStop();
            Runnable cb;
            synchronized (LOCK) {
                cb = activeEmergencyCallback;
            }
            exitMiniPillMode();
            if (cb != null) {
                try { cb.run(); } catch (Throwable ignored) {}
            }
        });
        pill.addView(stopBtn, stopLp);
        return pill;
    }

    private static void showOnMain(Context app, boolean fromWakeWord) {
        try {
            synchronized (LOCK) {
                if (activeOverlay != null && activeRoot != null && activeRoot.isAttachedToWindow()) {
                    activeOverlay.onSessionShown(true, fromWakeWord);
                    return;
                }
            }
            dismissOnMain();

            DisplayManager dm = app.getSystemService(DisplayManager.class);
            Display display = dm != null ? dm.getDisplay(Display.DEFAULT_DISPLAY) : null;
            Context winCtx = display != null
                    ? app.createDisplayContext(display)
                            .createWindowContext(WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY, null)
                    : app.createWindowContext(WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY, null);
            WindowManager wm = winCtx.getSystemService(WindowManager.class);
            if (wm == null) return;

            boolean night = (winCtx.getResources().getConfiguration().uiMode
                    & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
            int themeRes = night
                    ? android.R.style.Theme_Material_NoActionBar
                    : android.R.style.Theme_Material_Light_NoActionBar;
            Context themed = new ContextThemeWrapper(winCtx, themeRes);

            AssistantOverlayView overlay = new AssistantOverlayView(themed, new AssistantOverlayView.HostCallbacks() {
                @Override
                public void onDismissRequested() {
                    dismissOnMain();
                }

                @Override
                public void onRequestCameraSnap() {
                    dismissOnMain();
                    try {
                        Intent snap = new Intent(app, HeartAssistantActivity.class)
                                .putExtra(HeartAssistantActivity.EXTRA_SNAP_CAMERA, true)
                                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                                        | Intent.FLAG_ACTIVITY_CLEAR_TOP
                                        | Intent.FLAG_ACTIVITY_SINGLE_TOP);
                        app.startActivity(snap);
                    } catch (Exception e) {
                        Log.w(TAG, "Failed to hand off camera snap: " + e.getMessage());
                    }
                }

                @Override
                public void onRequestUnlock(Runnable onUnlocked) {
                    dismissOnMain();
                    try {
                        Intent unlock = new Intent(app, HeartAssistantActivity.class)
                                .putExtra(HeartAssistantActivity.EXTRA_REQUEST_UNLOCK, true)
                                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                                        | Intent.FLAG_ACTIVITY_CLEAR_TOP
                                        | Intent.FLAG_ACTIVITY_SINGLE_TOP);
                        app.startActivity(unlock);
                    } catch (Exception e) {
                        Log.w(TAG, "Failed to hand off unlock: " + e.getMessage());
                    }
                }
            });

            FrameLayout root = new FrameLayout(themed) {
                @Override
                public boolean dispatchKeyEvent(KeyEvent event) {
                    if (event != null && event.getKeyCode() == KeyEvent.KEYCODE_BACK) {
                        if (event.getAction() == KeyEvent.ACTION_UP && !event.isCanceled()) {
                            dismissOnMain();
                        }
                        return true;
                    }
                    return super.dispatchKeyEvent(event);
                }
            };
            root.addView(overlay, new FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.MATCH_PARENT,
                    FrameLayout.LayoutParams.MATCH_PARENT
            ));

            int flags = WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                    | WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS
                    | WindowManager.LayoutParams.FLAG_WATCH_OUTSIDE_TOUCH;
            if (wm.isCrossWindowBlurEnabled()) {
                flags |= WindowManager.LayoutParams.FLAG_BLUR_BEHIND;
            }
            WindowManager.LayoutParams lp = new WindowManager.LayoutParams(
                    WindowManager.LayoutParams.MATCH_PARENT,
                    WindowManager.LayoutParams.MATCH_PARENT,
                    WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                    flags,
                    PixelFormat.TRANSLUCENT
            );
            lp.gravity = Gravity.BOTTOM | Gravity.FILL_HORIZONTAL;
            lp.softInputMode = WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE;
            lp.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS;
            if (wm.isCrossWindowBlurEnabled()) {
                lp.setBlurBehindRadius(24);
            }
            lp.setTitle("BotHeartAssistantOverlay");

            wm.addView(root, lp);

            BroadcastReceiver screenOffReceiver = new BroadcastReceiver() {
                @Override
                public void onReceive(Context c, Intent intent) {
                    if (intent != null && Intent.ACTION_SCREEN_OFF.equals(intent.getAction())) {
                        // 息屏/锁屏等同急停：立即中止所有执行中的无障碍与多步任务
                        HeartAccessibilityService.triggerEmergencyStop();
                        dismissOnMain();
                    }
                }
            };
            try {
                app.registerReceiver(
                        screenOffReceiver,
                        new IntentFilter(Intent.ACTION_SCREEN_OFF),
                        Context.RECEIVER_NOT_EXPORTED
                );
            } catch (Exception ignored) {
                screenOffReceiver = null;
            }

            synchronized (LOCK) {
                activeWm = wm;
                activeRoot = root;
                activeOverlay = overlay;
                activeScreenOffReceiver = screenOffReceiver;
                activeAppContext = app;
                activeFullLp = lp;
                activePillView = null;
                activePillLabel = null;
                miniPillMode = false;
                activeEmergencyCallback = null;
            }

            overlay.onSessionShown(true, fromWakeWord);
            Log.i(TAG, "Assistant overlay window shown (fromWakeWord=" + fromWakeWord + ")");
        } catch (Throwable t) {
            Log.w(TAG, "Failed to attach TYPE_APPLICATION_OVERLAY: " + t.getMessage(), t);
            dismissOnMain();
        }
    }

    private static void dismissOnMain() {
        WindowManager wm;
        FrameLayout root;
        AssistantOverlayView overlay;
        BroadcastReceiver receiver;
        Context app;
        synchronized (LOCK) {
            wm = activeWm;
            root = activeRoot;
            overlay = activeOverlay;
            receiver = activeScreenOffReceiver;
            app = activeAppContext;
            activeWm = null;
            activeRoot = null;
            activeOverlay = null;
            activeScreenOffReceiver = null;
            activeAppContext = null;
            activeFullLp = null;
            activePillView = null;
            activePillLabel = null;
            miniPillMode = false;
            activeEmergencyCallback = null;
        }
        if (receiver != null && app != null) {
            try {
                app.unregisterReceiver(receiver);
            } catch (Exception ignored) {
            }
        }
        if (overlay != null) {
            try {
                overlay.destroy();
            } catch (Exception ignored) {
            }
        }
        if (wm != null && root != null) {
            try {
                if (root.isAttachedToWindow()) {
                    wm.removeViewImmediate(root);
                }
            } catch (Exception ignored) {
            }
        }
    }
}
