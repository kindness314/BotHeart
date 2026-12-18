package org.botheart.companion;

import android.app.NotificationManager;
import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.os.UserManager;

public final class MonitorWatchdogJob extends JobService {
    private static final int JOB = 723;
    static final int NOTICE = 724;
    static final String NOTIFIED = "watchdog_notified";
    private static final long PERIOD_MILLIS = 15 * 60_000L;
    private static final long START_GRACE_MILLIS = 5_000;
    private final Handler main = new Handler(Looper.getMainLooper());

    static void update(Context context) {
        if (!unlocked(context)) return;
        var store = new FocusStore(context);
        var scheduler = context.getSystemService(JobScheduler.class);
        if (!store.bedtimeEnabled() && !studyInProgress(store) && !store.keepAliveEnabled()) {
            if (scheduler.getPendingJob(JOB) != null) scheduler.cancel(JOB);
            clearNotice(context, store);
        } else if (scheduler.getPendingJob(JOB) == null) {
            var component = new ComponentName(context, MonitorWatchdogJob.class);
            var job = new JobInfo.Builder(JOB, component).setPeriodic(PERIOD_MILLIS).setPersisted(true).build();
            if (scheduler.schedule(job) != JobScheduler.RESULT_SUCCESS) {
                android.util.Log.w("MonitorWatchdog", "Unable to schedule monitor recovery check");
            }
        }
        StudyInboxJob.syncSchedule(context);
    }

    static boolean studyInProgress(FocusStore store) {
        return StudyLifecycle.canRestore(store.studyStatus()) && store.studyEnd() > System.currentTimeMillis();
    }

    static void clearNotice(Context context, FocusStore store) {
        if (!store.prefs.getBoolean(NOTIFIED, false)) return;
        if (FocusService.recoverySection(store, false) != null) return;
        store.prefs.edit().remove(NOTIFIED).apply();
        context.getSystemService(NotificationManager.class).cancel(NOTICE);
    }

    @Override public boolean onStartJob(JobParameters params) {
        if (!unlocked(this)) return false;
        FocusService.restoreAll(this, false);
        if (WakeWordService.isEnabled(this) && !WakeWordService.isLive()) {
            WakeWordService.startIfReady(this);
        }
        var store = new FocusStore(this);
        if (!store.bedtimeEnabled() && !studyInProgress(store) && !store.keepAliveEnabled()) {
            update(this);
            return false;
        }
        if (FocusService.recoverySection(store, store.prefs.getBoolean(NOTIFIED, false)) == null) return false;
        // Foreground service submission is asynchronous. Allow it to promote before publishing a warning.
        main.postDelayed(() -> {
            try {
                var section = FocusService.recoverySection(store, store.prefs.getBoolean(NOTIFIED, false));
                if (section != null && FocusService.postRecoveryNotice(this, NOTICE, section)) {
                    store.prefs.edit().putBoolean(NOTIFIED, true).apply();
                }
            } finally {
                jobFinished(params, false);
            }
        }, START_GRACE_MILLIS);
        return true;
    }

    @Override public boolean onStopJob(JobParameters params) {
        main.removeCallbacksAndMessages(null);
        return false;
    }

    private static boolean unlocked(Context context) {
        return context.getSystemService(UserManager.class).isUserUnlocked();
    }
}
