package org.botheart.companion;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.provider.MediaStore;
import android.view.WindowManager;
import android.widget.Toast;
import androidx.core.content.FileProvider;
import java.io.File;
import java.util.concurrent.Executors;

/**
 * 透明半屏「心」助理 Activity：承接 ACTION_ASSIST、蓝牙耳机 VOICE_COMMAND、
 * 快捷磁贴、离线唤醒词及 P2 相机拍图问心入口。
 */
public final class HeartAssistantActivity extends Activity {
    public static final String EXTRA_SNAP_CAMERA = "snap_camera";
    private static final int REQ_CAMERA_SNAP = 9104;

    private AssistantOverlayView overlayView;
    private File pendingCameraFile;
    private boolean awaitingCameraResult;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        overrideActivityTransition(OVERRIDE_TRANSITION_OPEN, 0, 0);
        overrideActivityTransition(OVERRIDE_TRANSITION_CLOSE, 0, 0);
        setShowWhenLocked(true);
        setTurnScreenOn(true);
        var w = getWindow();
        if (w != null) {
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
        }
        overlayView = new AssistantOverlayView(this, new AssistantOverlayView.HostCallbacks() {
            @Override
            public void onDismissRequested() {
                finish();
            }

            @Override
            public void onRequestCameraSnap() {
                launchCameraCapture();
            }
        });
        setContentView(overlayView);
        if (getIntent() != null && getIntent().getBooleanExtra(EXTRA_SNAP_CAMERA, false)) {
            overlayView.onSessionShown(false);
            launchCameraCapture();
        } else {
            overlayView.onSessionShown(true);
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (overlayView != null) {
            if (intent != null && intent.getBooleanExtra(EXTRA_SNAP_CAMERA, false)) {
                overlayView.onSessionShown(false);
                launchCameraCapture();
            } else {
                overlayView.onSessionShown(true);
            }
        }
    }

    private void launchCameraCapture() {
        try {
            File dir = new File(getCacheDir(), "chat-viewers");
            if (!dir.exists()) {
                //noinspection ResultOfMethodCallIgnored
                dir.mkdirs();
            }
            pendingCameraFile = new File(dir, "heart_snap_" + System.currentTimeMillis() + ".jpg");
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
        pendingCameraFile = null;
        if (resultCode != RESULT_OK || file == null || !file.isFile() || file.length() == 0L) {
            if (file != null) {
                //noinspection ResultOfMethodCallIgnored
                file.delete();
            }
            return;
        }
        Executors.newSingleThreadExecutor().execute(() -> {
            try {
                Bitmap bmp = BitmapFactory.decodeFile(file.getAbsolutePath());
                byte[] jpeg = ScreenContextExtractor.compressScreenshot(bmp);
                if (bmp != null && !bmp.isRecycled()) bmp.recycle();
                if (jpeg != null && jpeg.length > 0 && overlayView != null) {
                    overlayView.setCapturedPhoto(jpeg);
                }
            } finally {
                //noinspection ResultOfMethodCallIgnored
                file.delete();
            }
        });
    }

    @Override
    protected void onStop() {
        if (overlayView != null && !awaitingCameraResult) {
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
