package org.botheart.companion;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import java.util.concurrent.atomic.AtomicBoolean;

/** Restores ongoing monitoring after boot, app update, or headless revive / Doze idle alarms. */
public final class BedtimeBootReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        if (intent == null) return;
        String action = intent.getAction();
        if (Intent.ACTION_BOOT_COMPLETED.equals(action)
                || Intent.ACTION_MY_PACKAGE_REPLACED.equals(action)
                || FocusService.ACTION_REVIVE.equals(action)) {
            FocusService.channels(context);
            boolean restored = FocusService.restoreAll(context, false);
            if (!restored && FocusService.ACTION_REVIVE.equals(action)) {
                var store = new FocusStore(context);
                String section = FocusService.recoverySection(store, store.prefs.getBoolean(MonitorWatchdogJob.NOTIFIED, false));
                if (section != null && FocusService.postRecoveryNotice(context, MonitorWatchdogJob.NOTICE, section)) {
                    store.prefs.edit().putBoolean(MonitorWatchdogJob.NOTIFIED, true).apply();
                }
            }
            MonitorWatchdogJob.update(context);
            MailAlertJob.restore(context);
            WakeWordService.startIfReady(context);
        } else if (FocusService.ACTION_CONFIRM_BEDTIME_IDLE.equals(action)) {
            if (!FocusService.confirmBedtimeIdleIfLive()) {
                var pending = goAsync();
                var finished = new AtomicBoolean(false);
                var main = new Handler(Looper.getMainLooper());
                Runnable finishOnce = () -> {
                    if (pending != null && finished.compareAndSet(false, true)) pending.finish();
                };
                main.postDelayed(finishOnce, 8_000L);
                BedtimePresenceReporter.confirmIdleFromBackground(context.getApplicationContext(), () -> {
                    main.removeCallbacks(finishOnce);
                    finishOnce.run();
                });
            }
        }
    }
}
