package org.botheart.companion;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import android.widget.Toast;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * 内部非导出广播接收器（#28）：专供桌面微件「我睡了」按钮直连，
 * 与对外导出的 BROWSABLE 深链 QuickActionActivity 隔离。
 */
public final class WidgetActionReceiver extends BroadcastReceiver {
    static final String ACTION_WIDGET_SLEEP = "org.botheart.companion.ACTION_WIDGET_SLEEP";

    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null || !ACTION_WIDGET_SLEEP.equals(intent.getAction())) return;
        Context app = context.getApplicationContext();
        var store = new FocusStore(app);
        PendingResult pending = goAsync();
        var finished = new AtomicBoolean(false);
        var main = new Handler(Looper.getMainLooper());
        Runnable finishOnce = () -> {
            if (pending != null && finished.compareAndSet(false, true)) pending.finish();
        };
        main.postDelayed(finishOnce, 8_000L);
        Toast.makeText(app, "正在同步入睡状态…", Toast.LENGTH_SHORT).show();
        BedtimePresenceReporter.reportSleepNow(app, store.bedtimeStart(), store.bedtimeEnd(), result -> {
            try {
                CompanionWidgetProvider.requestUpdate(app);
                String msg = switch (result) {
                    case SUCCESS -> "已告诉心你准备睡了，今晚不再催睡";
                    case OUTSIDE_WINDOW -> "已同步状态，但当前不在睡前守护时段，未抑制今晚后续催睡";
                    case UNPAIRED -> "本机尚未配对，无法同步入睡状态";
                    case FAILED -> "同步入睡状态失败，请检查网络后重试";
                };
                Toast.makeText(app, msg, Toast.LENGTH_SHORT).show();
            } finally {
                main.removeCallbacks(finishOnce);
                finishOnce.run();
            }
        });
    }
}
