package org.botheart.companion;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** Restores ongoing monitoring after boot or an app update. */
public final class BedtimeBootReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        String action = intent.getAction();
        if (Intent.ACTION_BOOT_COMPLETED.equals(action)
                || Intent.ACTION_MY_PACKAGE_REPLACED.equals(action)
                || FocusService.ACTION_REVIVE.equals(action)) {
            FocusService.channels(context);
            FocusService.restoreBedtime(context, false);
            FocusService.restoreStudy(context, false);
            FocusService.restoreKeepAlive(context, false);
            MonitorWatchdogJob.update(context);
            MailAlertJob.restore(context);
        }
    }
}
