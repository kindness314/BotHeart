package org.botheart.companion;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.widget.Toast;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;

/**
 * 透明快捷动作入口：承接小爱捷径、小米智能场景与 NFC 床头贴深链。
 * #28：对外导出的 BROWSABLE 深链执行变更状态操作（sleep / bedtime-toggle）前，
 * 必须携带匹配本机 quickActionToken 的 ?token= 参数，否则强制弹出人工确认框，防止恶意网页静默触发。
 */
public final class QuickActionActivity extends Activity {
    static final String ACTION_SLEEP = "sleep";
    static final String ACTION_BEDTIME_TOGGLE = "bedtime-toggle";
    static final String ACTION_CHAT = "chat";
    static final String ACTION_CALENDAR = "calendar";

    private AlertDialog confirmDialog;

    static String parseAction(Uri uri) {
        if (uri == null || !"botheart".equalsIgnoreCase(uri.getScheme())) return "";
        if (!"action".equalsIgnoreCase(uri.getHost())) return "";
        String path = uri.getPath();
        if (path == null) return "";
        String clean = path.startsWith("/") ? path.substring(1) : path;
        return clean.trim().toLowerCase(java.util.Locale.ROOT);
    }

    static String parseToken(Uri uri) {
        if (uri == null) return "";
        try {
            String token = uri.getQueryParameter("token");
            return token == null ? "" : token.trim();
        } catch (Exception ignored) {
            return "";
        }
    }

    static boolean isMutatingAction(String action) {
        return ACTION_SLEEP.equals(action) || ACTION_BEDTIME_TOGGLE.equals(action);
    }

    static boolean isAuthorizedToken(String expected, String provided) {
        if (expected == null || expected.isBlank() || provided == null || provided.isBlank()) return false;
        return MessageDigest.isEqual(
                expected.getBytes(StandardCharsets.UTF_8),
                provided.getBytes(StandardCharsets.UTF_8)
        );
    }

    static String buildAuthorizedDeepLink(String action, String token) {
        String cleanAction = action == null ? ACTION_SLEEP : action.trim();
        String cleanToken = token == null ? "" : token.trim();
        if (cleanToken.isEmpty()) return "botheart://action/" + cleanAction;
        return "botheart://action/" + cleanAction + "?token=" + cleanToken;
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (getWindow() != null) {
            try {
                getWindow().setHideOverlayWindows(true);
            } catch (SecurityException ignored) {
            }
        }
        handle(getIntent());
    }

    private void handle(Intent intent) {
        Uri uri = intent == null ? null : intent.getData();
        String action = parseAction(uri);
        if (!isMutatingAction(action)) {
            switch (action) {
                case ACTION_CALENDAR -> openMain("calendar");
                case ACTION_CHAT -> openMain("chat");
                default -> openMain("chat");
            }
            finish();
            return;
        }

        var store = new FocusStore(getApplicationContext());
        if (isAuthorizedToken(store.quickActionToken(), parseToken(uri))) {
            executeMutating(action, store);
            finish();
            return;
        }

        String prompt = ACTION_SLEEP.equals(action)
                ? "外部链接请求同步「我准备睡了」，今晚将停止后续 QQ 催睡。确认执行吗？"
                : "外部链接请求切换「睡前守护」开关。确认执行吗？";
        var dialog = new AlertDialog.Builder(this, android.R.style.Theme_Material_Light_Dialog_Alert)
                .setTitle("确认快捷操作")
                .setMessage(prompt)
                .setPositiveButton("确认执行", (d, which) -> {
                    executeMutating(action, store);
                    finish();
                })
                .setNegativeButton("取消", (d, which) -> finish())
                .setOnCancelListener(d -> finish())
                .create();
        dialog.setCanceledOnTouchOutside(true);
        confirmDialog = dialog;
        dialog.show();
        if (dialog.getWindow() != null) {
            try {
                dialog.getWindow().setHideOverlayWindows(true);
            } catch (SecurityException ignored) {
            }
        }
        var positive = dialog.getButton(AlertDialog.BUTTON_POSITIVE);
        if (positive != null) {
            positive.setFilterTouchesWhenObscured(true);
        }
    }

    @Override
    protected void onDestroy() {
        if (confirmDialog != null && confirmDialog.isShowing()) {
            confirmDialog.dismiss();
        }
        confirmDialog = null;
        super.onDestroy();
    }

    private void executeMutating(String action, FocusStore store) {
        var app = getApplicationContext();
        switch (action) {
            case ACTION_SLEEP -> {
                Toast.makeText(app, "正在同步入睡状态…", Toast.LENGTH_SHORT).show();
                BedtimePresenceReporter.reportSleepNow(app, store.bedtimeStart(), store.bedtimeEnd(), result -> {
                    CompanionWidgetProvider.requestUpdate(app);
                    String msg = switch (result) {
                        case SUCCESS -> "已告诉心你准备睡了，今晚不再催睡";
                        case OUTSIDE_WINDOW -> "已同步状态，但当前不在睡前守护时段，未抑制今晚后续催睡";
                        case UNPAIRED -> "本机尚未配对，无法同步入睡状态";
                        case FAILED -> "同步入睡状态失败，请检查网络后重试";
                    };
                    Toast.makeText(app, msg, Toast.LENGTH_SHORT).show();
                });
            }
            case ACTION_BEDTIME_TOGGLE -> {
                if (store.bedtimeEnabled()) {
                    FocusService.disableBedtime(app);
                    Toast.makeText(app, "已关闭睡前守护", Toast.LENGTH_SHORT).show();
                } else if (FocusService.enableBedtime(app)) {
                    Toast.makeText(app, "已开启睡前守护", Toast.LENGTH_SHORT).show();
                } else {
                    openMain("bedtime");
                }
                CompanionWidgetProvider.requestUpdate(app);
            }
            default -> { }
        }
    }

    private void openMain(String section) {
        var open = new Intent(this, ComposeActivity.class)
                .putExtra(CompanionWidgetProvider.SECTION_EXTRA, section)
                .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        startActivity(open);
    }
}
