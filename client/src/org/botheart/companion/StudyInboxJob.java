package org.botheart.companion;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
public final class StudyInboxJob extends JobService {
    static final String OPEN_STUDY = "org.botheart.companion.OPEN_STUDY";
    private static final String CHANNEL = "study_inbox";
    private static final int JOB = 721, NOTICE = 722;
    private Thread worker;

    static boolean enabled(Context context) {
        return prefs(context).getBoolean("enabled", false);
    }

    static boolean enable(Context context, boolean enabled) {
        var scheduler = context.getSystemService(JobScheduler.class);
        if (enabled && !schedule(context, scheduler)) return false;
        prefs(context).edit().putBoolean("enabled", enabled).apply();
        if (!enabled) {
            scheduler.cancel(JOB);
            context.getSystemService(NotificationManager.class).cancel(NOTICE);
        }
        return true;
    }

    private static boolean schedule(Context context, JobScheduler scheduler) {
        var component = new ComponentName(context, StudyInboxJob.class);
        var job = new JobInfo.Builder(JOB, component).setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(15 * 60_000L).setPersisted(true).build();
        return scheduler.schedule(job) == JobScheduler.RESULT_SUCCESS;
    }

    private static android.content.SharedPreferences prefs(Context context) {
        return context.getSharedPreferences("study_inbox", MODE_PRIVATE);
    }

    @Override public boolean onStartJob(JobParameters params) {
        if (!enabled(this)) return false;
        worker = new Thread(() -> {
            var completed = Thread.currentThread();
            try {
                var connection = ChatConnection.load(this);
                var task = connection == null ? null : StudyTask.parse(connection.call("GET", "study", null).optJSONObject("study"));
                if (!Thread.currentThread().isInterrupted() && enabled(this)) announce(task);
            } catch (Exception unavailable) {
                android.util.Log.d("StudyInbox", "Study inbox unavailable");
            }
            getMainExecutor().execute(() -> {
                if (worker != completed) return;
                worker = null;
                jobFinished(params, false);
            });
        }, "study-inbox");
        worker.start();
        return true;
    }

    @Override public boolean onStopJob(JobParameters params) {
        if (worker != null) worker.interrupt();
        worker = null;
        return false;
    }

    private void announce(StudyTask task) {
        if (task == null || !task.pending() || !task.source().equals("qq")) return;
        var settings = prefs(this);
        if (task.id().equals(settings.getString("notified", ""))) return;
        var manager = getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "QQ 复习任务", NotificationManager.IMPORTANCE_DEFAULT));
        if (!manager.areNotificationsEnabled() || manager.getNotificationChannel(CHANNEL).getImportance() == NotificationManager.IMPORTANCE_NONE) return;
        var open = new Intent(this, ComposeActivity.class).setAction(OPEN_STUDY).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP);
        var target = PendingIntent.getActivity(this, NOTICE, open, PendingIntent.FLAG_IMMUTABLE);
        var notification = new Notification.Builder(this, CHANNEL).setSmallIcon(R.drawable.heartbeat)
                .setContentTitle("有一项复习任务待开启").setContentText("点此确认并开始检测")
                .setVisibility(Notification.VISIBILITY_PRIVATE).setContentIntent(target).setAutoCancel(true).build();
        manager.notify(NOTICE, notification);
        settings.edit().putString("notified", task.id()).apply();
    }
}
