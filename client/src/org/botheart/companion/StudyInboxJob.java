package org.botheart.companion;

import android.app.Notification;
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
            context.getSystemService(NotificationManager.class).cancel(NOTICE);
            syncSchedule(context);
        }
        return true;
    }

    /** R2-14：当 QQ 复习通知开启或本机有进行中的复习监测时保持后台轮询，以便远端停止时能在后台关闭 FocusService。 */
    static void syncSchedule(Context context) {
        var scheduler = context.getSystemService(JobScheduler.class);
        if (scheduler == null) return;
        boolean needJob = enabled(context) || MonitorWatchdogJob.studyInProgress(new FocusStore(context));
        if (needJob) {
            if (scheduler.getPendingJob(JOB) == null) schedule(context, scheduler);
        } else {
            scheduler.cancel(JOB);
            var manager = context.getSystemService(NotificationManager.class);
            if (manager != null) manager.cancel(NOTICE);
        }
    }

    static boolean shouldStopLocalFromBackground(String localStatus, String localId, long localEnd, long now, StudyTask remote) {
        return StudyLifecycle.shouldStopLocal(
                localStatus,
                localId,
                localEnd,
                now,
                remote == null ? null : remote.id(),
                remote == null ? null : remote.status()
        );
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

    static boolean snapshotStillMatches(
            String snapGen, String curGen, String snapId, String curId, long snapEnd, long curEnd
    ) {
        if (snapGen == null || snapGen.isEmpty() || !snapGen.equals(curGen)) return false;
        if (snapId == null || snapId.isBlank() || !snapId.equals(curId)) return false;
        return snapEnd == curEnd;
    }

    /** P2-F02：仅当服务端明确返回 `"study": null` 才允许按缺席停本地检测；`{}` / HTTP 204 或非空解析失败绝不误停。 */
    static boolean allowsRemoteReconcile(org.json.JSONObject response, StudyTask parsed) {
        if (response == null) return false;
        if (parsed != null) return true;
        return response.has("study") && response.isNull("study");
    }

    private record LocalStudySnapshot(String pairingGen, String studyId, long studyEnd) {}

    @Override public boolean onStartJob(JobParameters params) {
        if (worker != null) {
            worker.interrupt();
            worker = null;
        }
        var initialStore = new FocusStore(this);
        boolean inboxEnabled = enabled(this);
        boolean localActive = MonitorWatchdogJob.studyInProgress(initialStore);
        if (!inboxEnabled && !localActive) {
            syncSchedule(this);
            return false;
        }
        long startedGeneration = generation;
        // P1-10：请求前先捕获配对代际与本机复习任务快照，防止旧响应回来误停请求期间新启动的任务
        var snapshot = new LocalStudySnapshot(
                ChatConnection.ensureLegacyPairingGen(this),
                initialStore.studyId(),
                initialStore.studyEnd()
        );
        worker = new Thread(() -> {
            var completed = Thread.currentThread();
            StudyTask task;
            boolean allowReconcile;
            try {
                if (snapshot.pairingGen().isEmpty()
                        || !snapshot.pairingGen().equals(ChatConnection.activePairingGen(this))) {
                    getMainExecutor().execute(() -> finish(completed, params));
                    return;
                }
                var connection = ChatConnection.load(this);
                if (connection == null) {
                    getMainExecutor().execute(() -> finish(completed, params));
                    return;
                }
                var resp = connection.call("GET", "study", null);
                task = StudyTask.parse(resp.optJSONObject("study"));
                allowReconcile = allowsRemoteReconcile(resp, task);
            } catch (Exception unavailable) {
                android.util.Log.d("StudyInbox", "Study inbox unavailable");
                getMainExecutor().execute(() -> finish(completed, params));
                return;
            }
            boolean canReconcile = allowReconcile;
            getMainExecutor().execute(() -> {
                if (worker != completed) return;
                try {
                    if (snapshot.pairingGen().equals(ChatConnection.activePairingGen(this))) {
                        if (canReconcile) reconcileRemoteStop(snapshot, task);
                        updateNotice(task, startedGeneration);
                    }
                    syncSchedule(this);
                } finally {
                    finish(completed, params);
                }
            });
        }, "study-inbox");
        worker.start();
        return true;
    }

    private void reconcileRemoteStop(LocalStudySnapshot snapshot, StudyTask task) {
        var store = new FocusStore(this);
        if (!snapshotStillMatches(
                snapshot.pairingGen(),
                ChatConnection.activePairingGen(this),
                snapshot.studyId(),
                store.studyId(),
                snapshot.studyEnd(),
                store.studyEnd()
        )) {
            return;
        }
        if (shouldStopLocalFromBackground(store.studyStatus(), store.studyId(), store.studyEnd(), System.currentTimeMillis(), task)) {
            StudyStopSyncJob.clearLocallyStartedIfMatches(this, store.studyId());
            FocusService.stopStudyFromRemote(this);
        }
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
        FocusService.channels(this);
        if (!manager.areNotificationsEnabled() || manager.getNotificationChannel(FocusService.ALERT).getImportance() == NotificationManager.IMPORTANCE_NONE) return;
        var open = new Intent(this, ComposeActivity.class).setAction(OPEN_STUDY).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP);
        var target = PendingIntent.getActivity(this, NOTICE, open, PendingIntent.FLAG_IMMUTABLE);
        var notification = new Notification.Builder(this, FocusService.ALERT).setSmallIcon(R.drawable.heartbeat)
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
