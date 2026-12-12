package org.botheart.companion;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.widget.Toast;

/**
 * 透明快捷动作入口：承接小爱捷径、小米智能场景、NFC 床头贴与桌面微件深链。
 */
public final class QuickActionActivity extends Activity {
    static final String ACTION_SLEEP = "sleep";
    static final String ACTION_BEDTIME_TOGGLE = "bedtime-toggle";
    static final String ACTION_CHAT = "chat";
    static final String ACTION_CALENDAR = "calendar";

    static String parseAction(Uri uri) {
        if (uri == null || !"botheart".equalsIgnoreCase(uri.getScheme())) return "";
        if (!"action".equalsIgnoreCase(uri.getHost())) return "";
        String path = uri.getPath();
        if (path == null) return "";
        String clean = path.startsWith("/") ? path.substring(1) : path;
        return clean.trim().toLowerCase(java.util.Locale.ROOT);
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        handle(getIntent());
        finish();
    }

    private void handle(Intent intent) {
        String action = parseAction(intent == null ? null : intent.getData());
        var app = getApplicationContext();
        var store = new FocusStore(app);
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
            case ACTION_CALENDAR -> openMain("calendar");
            case ACTION_CHAT -> openMain("chat");
            default -> openMain("chat");
        }
    }

    private void openMain(String section) {
        var open = new Intent(this, ComposeActivity.class)
                .putExtra(CompanionWidgetProvider.SECTION_EXTRA, section)
                .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        startActivity(open);
    }
}
