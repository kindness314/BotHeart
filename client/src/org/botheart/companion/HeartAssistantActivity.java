package org.botheart.companion;

import android.app.Activity;
import android.app.KeyguardManager;
import android.content.Context;
import android.content.Intent;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.graphics.Matrix;
import android.media.ExifInterface;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.provider.MediaStore;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.widget.Toast;
import androidx.core.content.FileProvider;
import java.io.File;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * 透明半屏「心」助理 Activity：承接 ACTION_ASSIST、蓝牙耳机 VOICE_COMMAND、
 * 快捷磁贴、离线唤醒词及 P2 相机拍图问心入口。
 */
public final class HeartAssistantActivity extends Activity {
    public static final String EXTRA_SNAP_CAMERA = "snap_camera";
    public static final String EXTRA_FROM_WAKE_WORD = "from_wake_word";
    public static final String EXTRA_REQUEST_UNLOCK = "request_unlock";
    private static final int REQ_CAMERA_SNAP = 9104;
    private static final int MAX_DECODE_DIM = 1440;
    private static final ExecutorService PHOTO_EXECUTOR = Executors.newSingleThreadExecutor(r -> {
        var t = new Thread(r, "heart-photo-decode");
        t.setDaemon(true);
        return t;
    });

    private static final long TRANSIENT_STOP_GRACE_MS = 750L;
    private static final long DEFERRED_FINISH_DELAY_MS = 380L;

    private final Handler main = new Handler(Looper.getMainLooper());
    private AssistantOverlayView overlayView;
    private File pendingCameraFile;
    private int pendingPhotoSessionGen = -1;
    private boolean awaitingCameraResult;
    private boolean activityResumed;
    private long shownAtElapsedMs;
    private final Runnable deferredStopCleanup = () -> {
        if (!activityResumed && overlayView != null && !awaitingCameraResult
                && !isChangingConfigurations() && !isFinishing()) {
            overlayView.onSessionHidden();
            finish();
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        overrideActivityTransition(OVERRIDE_TRANSITION_OPEN, 0, 0);
        overrideActivityTransition(OVERRIDE_TRANSITION_CLOSE, 0, 0);
        setShowWhenLocked(true);
        setTurnScreenOn(true);

        overlayView = new AssistantOverlayView(this, new AssistantOverlayView.HostCallbacks() {
            @Override
            public void onDismissRequested() {
                finish();
            }

            @Override
            public void onRequestCameraSnap() {
                launchCameraCapture();
            }

            @Override
            public void onRequestUnlock(Runnable onUnlocked) {
                requestUnlock(onUnlocked);
            }
        });
        setContentView(overlayView);
        configureWindowAppearance();
        AssistantWindowHost.dismiss();
        WakeWordService.startIfReady(this);
        shownAtElapsedMs = SystemClock.elapsedRealtime();
        handleLaunchIntent(getIntent());
    }

    @Override
    protected void onStart() {
        super.onStart();
        main.removeCallbacks(deferredStopCleanup);
    }

    @Override
    protected void onResume() {
        super.onResume();
        activityResumed = true;
        main.removeCallbacks(deferredStopCleanup);
    }

    @Override
    protected void onPause() {
        activityResumed = false;
        super.onPause();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        main.removeCallbacks(deferredStopCleanup);
        shownAtElapsedMs = SystemClock.elapsedRealtime();
        setIntent(intent);
        configureWindowAppearance();
        if (overlayView != null) {
            handleLaunchIntent(intent);
        }
    }

    private void handleLaunchIntent(Intent intent) {
        boolean snap = intent != null && intent.getBooleanExtra(EXTRA_SNAP_CAMERA, false);
        boolean fromWake = intent != null && intent.getBooleanExtra(EXTRA_FROM_WAKE_WORD, false);
        boolean unlockOnly = intent != null && intent.getBooleanExtra(EXTRA_REQUEST_UNLOCK, false);
        if (unlockOnly) {
            overlayView.onSessionShown(false, false);
            requestUnlock(() -> {
                if (overlayView != null && !PhoneActionExecutor.isDeviceLocked(this)) {
                    overlayView.onSessionShown(true, false);
                }
            });
            return;
        }
        if (snap) {
            overlayView.onSessionShown(false, false);
            if (PhoneActionExecutor.isDeviceLocked(this)) {
                requestUnlock(() -> {
                    if (!PhoneActionExecutor.isDeviceLocked(this)) launchCameraCapture();
                });
            } else {
                launchCameraCapture();
            }
        } else {
            overlayView.onSessionShown(true, fromWake);
        }
    }

    private void configureWindowAppearance() {
        var w = getWindow();
        if (w == null) return;
        w.setDecorFitsSystemWindows(false);
        w.clearFlags(WindowManager.LayoutParams.FLAG_TRANSLUCENT_STATUS
                | WindowManager.LayoutParams.FLAG_TRANSLUCENT_NAVIGATION);
        w.addFlags(WindowManager.LayoutParams.FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS);
        w.setStatusBarColor(Color.TRANSPARENT);
        w.setNavigationBarColor(Color.TRANSPARENT);
        w.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
        WindowManager.LayoutParams attrs = w.getAttributes();
        attrs.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS;
        WindowManager wm = getWindowManager();
        if (wm != null && wm.isCrossWindowBlurEnabled()) {
            w.addFlags(WindowManager.LayoutParams.FLAG_BLUR_BEHIND);
            attrs.setBlurBehindRadius(24);
        }
        w.setAttributes(attrs);

        // P1-11：确保 DecorView 已挂载后再同步顶部状态栏与底部导航栏图标极性（浅色背景配深色图标）
        boolean night = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)
                == Configuration.UI_MODE_NIGHT_YES;
        w.getDecorView();
        WindowInsetsController ctrl = w.getInsetsController();
        if (ctrl != null) {
            int mask = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                    | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
            ctrl.setSystemBarsAppearance(night ? 0 : mask, mask);
        }
    }

    private void requestUnlock(Runnable onUnlocked) {
        KeyguardManager km = (KeyguardManager) getSystemService(Context.KEYGUARD_SERVICE);
        if (km == null) {
            // fail-closed：无法获取锁屏服务时绝不放行敏感操作
            Toast.makeText(this, "无法确认锁屏状态，请先手动解锁手机后再试。", Toast.LENGTH_SHORT).show();
            return;
        }
        if (!km.isKeyguardLocked()) {
            if (onUnlocked != null) onUnlocked.run();
            return;
        }
        km.requestDismissKeyguard(this, new KeyguardManager.KeyguardDismissCallback() {
            @Override
            public void onDismissSucceeded() {
                if (onUnlocked != null) runOnUiThread(onUnlocked);
            }

            @Override
            public void onDismissCancelled() {
                runOnUiThread(() -> Toast.makeText(HeartAssistantActivity.this,
                        "已取消解锁，锁屏状态下仅支持基础本机快捷操作。", Toast.LENGTH_SHORT).show());
            }

            @Override
            public void onDismissError() {
                runOnUiThread(() -> Toast.makeText(HeartAssistantActivity.this,
                        "请先手动解锁手机后再继续。", Toast.LENGTH_SHORT).show());
            }
        });
    }

    private void launchCameraCapture() {
        if (PhoneActionExecutor.isDeviceLocked(this)) {
            requestUnlock(this::launchCameraCapture);
            return;
        }
        try {
            File dir = new File(getCacheDir(), "chat-viewers");
            if (!dir.exists()) {
                //noinspection ResultOfMethodCallIgnored
                dir.mkdirs();
            }
            pendingCameraFile = new File(dir, "heart_snap_" + System.currentTimeMillis() + ".jpg");
            pendingPhotoSessionGen = overlayView != null ? overlayView.currentSessionGen() : -1;
            Uri uri = FileProvider.getUriForFile(this, getPackageName() + ".chat.files", pendingCameraFile);
            var intent = new Intent(MediaStore.ACTION_IMAGE_CAPTURE)
                    .putExtra(MediaStore.EXTRA_OUTPUT, uri)
                    .addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
            awaitingCameraResult = true;
            startActivityForResult(intent, REQ_CAMERA_SNAP);
        } catch (Exception e) {
            awaitingCameraResult = false;
            Toast.makeText(this, "无法打开系统相机，请重试。", Toast.LENGTH_SHORT).show();
        }
    }

    @Override
    @SuppressWarnings("deprecation")
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQ_CAMERA_SNAP) return;
        awaitingCameraResult = false;
        File file = pendingCameraFile;
        int expectedGen = pendingPhotoSessionGen;
        pendingCameraFile = null;
        pendingPhotoSessionGen = -1;
        if (resultCode != RESULT_OK || file == null || !file.isFile() || file.length() == 0L) {
            if (file != null) {
                //noinspection ResultOfMethodCallIgnored
                file.delete();
            }
            return;
        }
        PHOTO_EXECUTOR.execute(() -> {
            Bitmap bmp = null;
            try {
                bmp = decodeSampledUprightBitmap(file);
                byte[] jpeg = ScreenContextExtractor.compressScreenshot(bmp);
                if (jpeg != null && jpeg.length > 0 && overlayView != null) {
                    overlayView.setCapturedPhoto(jpeg, expectedGen);
                }
            } finally {
                if (bmp != null && !bmp.isRecycled()) bmp.recycle();
                //noinspection ResultOfMethodCallIgnored
                file.delete();
            }
        });
    }

    private static Bitmap decodeSampledUprightBitmap(File file) {
        var bounds = new BitmapFactory.Options();
        bounds.inJustDecodeBounds = true;
        BitmapFactory.decodeFile(file.getAbsolutePath(), bounds);
        int sample = 1;
        int maxSide = Math.max(bounds.outWidth, bounds.outHeight);
        while (maxSide / sample > MAX_DECODE_DIM * 2) {
            sample *= 2;
        }
        var opts = new BitmapFactory.Options();
        opts.inSampleSize = sample;
        Bitmap raw = BitmapFactory.decodeFile(file.getAbsolutePath(), opts);
        if (raw == null) return null;
        try {
            var exif = new ExifInterface(file.getAbsolutePath());
            int orient = exif.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL);
            int deg = switch (orient) {
                case ExifInterface.ORIENTATION_ROTATE_90 -> 90;
                case ExifInterface.ORIENTATION_ROTATE_180 -> 180;
                case ExifInterface.ORIENTATION_ROTATE_270 -> 270;
                default -> 0;
            };
            if (deg != 0) {
                var matrix = new Matrix();
                matrix.postRotate(deg);
                Bitmap rotated = Bitmap.createBitmap(raw, 0, 0, raw.getWidth(), raw.getHeight(), matrix, true);
                if (rotated != raw) raw.recycle();
                return rotated;
            }
        } catch (Exception ignored) {
        }
        return raw;
    }

    @Override
    protected void onStop() {
        activityResumed = false;
        if (overlayView != null && !awaitingCameraResult) {
            PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
            boolean screenInteractive = pm == null || pm.isInteractive();
            long aliveMs = SystemClock.elapsedRealtime() - shownAtElapsedMs;
            // HyperOS 控制中心收起或切换过渡期内可能闪现一次瞬态 onStop：750ms 内且屏幕仍亮时延时 380ms 复核，避免刚唤起就自杀
            if (screenInteractive && aliveMs < TRANSIENT_STOP_GRACE_MS
                    && !isChangingConfigurations() && !isFinishing()) {
                main.removeCallbacks(deferredStopCleanup);
                main.postDelayed(deferredStopCleanup, DEFERRED_FINISH_DELAY_MS);
            } else {
                main.removeCallbacks(deferredStopCleanup);
                overlayView.onSessionHidden();
                // P1-B：退到后台或锁屏息屏直接结束瞬态助理 Activity，避免再次亮屏遗留空白僵死浮层
                if (!isChangingConfigurations() && !isFinishing()) {
                    finish();
                }
            }
        }
        super.onStop();
    }

    @Override
    protected void onDestroy() {
        main.removeCallbacks(deferredStopCleanup);
        if (overlayView != null) {
            overlayView.destroy();
            overlayView = null;
        }
        super.onDestroy();
    }
}
