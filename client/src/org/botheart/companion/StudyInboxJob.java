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
    // Job callbacks and the settings switch run on the main thread.
    private static long generation;
    enum InboxAction { IGNORE, CANCEL, POST }
    private Thread worker;

    static boolean enabled(Context context) {
        return prefs(context).getBoolean("enabled", false);
    }

    static boolean enable(Context context, boolean enabled) {
        var scheduler = context.getSystemService(JobScheduler.class);
        if (enabled && !schedule(context, scheduler)) return false;
        generation++;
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
        long startedGeneration = generation;
        worker = new Thread(() -> {
            var completed = Thread.currentThread();
            StudyTask task;
            try {
                var connection = ChatConnection.load(this);
                task = connection == null ? null : StudyTask.parse(connection.call("GET", "study", null).optJSONObject("study"));
            } catch (Exception unavailable) {
                android.util.Log.d("StudyInbox", "Study inbox unavailable");
                getMainExecutor().execute(() -> finish(completed, params));
                return;
            }
            getMainExecutor().execute(() -> {
                if (worker != completed) return;
                try {
                    updateNotice(task, startedGeneration);
                } finally {
                    finish(completed, params);
                }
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

    private void finish(Thread completed, JobParameters params) {
        if (worker != completed) return;
        worker = null;
        jobFinished(params, false);
    }

    static InboxAction inboxAction(long startedGeneration, long currentGeneration, boolean enabled,
                                  StudyTask task, String notifiedId, long now) {
        if (!enabled || startedGeneration != currentGeneration) return InboxAction.IGNORE;
        if (task == null || !task.status().equals("pending") || !task.source().equals("qq") || task.endsAt() <= now) {
            return InboxAction.CANCEL;
        }
        return task.id().equals(notifiedId) ? InboxAction.IGNORE : InboxAction.POST;
    }

    private void updateNotice(StudyTask task, long startedGeneration) {
        var settings = prefs(this);
        long now = System.currentTimeMillis();
        var action = inboxAction(startedGeneration, generation, enabled(this), task, settings.getString("notified", ""), now);
        if (action == InboxAction.IGNORE) return;
        var manager = getSystemService(NotificationManager.class);
        if (action == InboxAction.CANCEL) {
            manager.cancel(NOTICE);
            return;
        }
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "QQ 复习任务", NotificationManager.IMPORTANCE_DEFAULT));
        if (!manager.areNotificationsEnabled() || manager.getNotificationChannel(CHANNEL).getImportance() == NotificationManager.IMPORTANCE_NONE) return;
        var open = new Intent(this, ComposeActivity.class).setAction(OPEN_STUDY).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP);
        var target = PendingIntent.getActivity(this, NOTICE, open, PendingIntent.FLAG_IMMUTABLE);
        var notification = new Notification.Builder(this, CHANNEL).setSmallIcon(R.drawable.heartbeat)
                .setContentTitle("有一项复习任务待开启").setContentText("点此确认并开始检测")
                .setVisibility(Notification.VISIBILITY_PRIVATE).setContentIntent(target)
                .setTimeoutAfter(task.endsAt() - now).setAutoCancel(true).build();
        try {
            manager.notify(NOTICE, notification);
        } catch (SecurityException revoked) {
            return;
        }
        settings.edit().putString("notified", task.id()).apply();
    }
}
