package org.botheart.companion;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.widget.Toast;

/**
 * 透明快捷动作入口：承接小爱捷径、小米智能场景、NFC 床头贴与桌面微件深链。
 * 支持：
 * - botheart://action/sleep          一键报入睡（停掉今夜后续 QQ 催睡）
 * - botheart://action/bedtime-toggle 一键切换睡前守护
 * - botheart://action/chat           直达私聊
 * - botheart://action/calendar       直达日程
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
        var store = new FocusStore(this);
        switch (action) {
            case ACTION_SLEEP -> {
                BedtimePresenceReporter.reportSleepNow(this, store.bedtimeStart(), store.bedtimeEnd());
                CompanionWidgetProvider.requestUpdate(this);
                Toast.makeText(this, "已告诉心你准备睡了，今晚不再催睡", Toast.LENGTH_SHORT).show();
            }
            case ACTION_BEDTIME_TOGGLE -> {
                if (store.bedtimeEnabled()) {
                    FocusService.disableBedtime(this);
                    Toast.makeText(this, "已关闭睡前守护", Toast.LENGTH_SHORT).show();
                } else if (FocusService.enableBedtime(this)) {
                    Toast.makeText(this, "已开启睡前守护", Toast.LENGTH_SHORT).show();
                } else {
                    openMain("bedtime");
                }
                CompanionWidgetProvider.requestUpdate(this);
            }
            case ACTION_CALENDAR -> openMain("calendar");
            case ACTION_CHAT -> openMain("chat");
            default -> openMain("chat");
        }
    }

    private void openMain(String section) {
        var open = new Intent(this, ComposeActivity.class)
                .putExtra("companion_section", section)
                .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        startActivity(open);
    }
}
