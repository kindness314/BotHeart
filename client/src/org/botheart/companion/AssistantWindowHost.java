package org.botheart.companion;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.res.Configuration;
import android.graphics.PixelFormat;
import android.hardware.display.DisplayManager;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.util.Log;
import android.view.ContextThemeWrapper;
import android.view.Display;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.WindowManager;
import android.widget.FrameLayout;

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
