package org.botheart.companion;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.SharedPreferences;
import org.json.JSONObject;

/**
 * 后台复习停止状态同步器（R2-14 / P2-10）：
 * 当用户在 Activity 已销毁状态下通过通知栏停止复习（或本机自然结束）时，
 * 通过持久化 JobService 向服务端补报 POST /companion/v1/study {status: "stopped"}。
 */
public final class StudyStopSyncJob extends JobService {
    static final int JOB_ID = 756;
    private static final String PREFS = "study_stop_sync";
    private static final String KEY_STUDY_ID = "pending_study_id";
    private static final String KEY_PAIRING_GEN = "pending_pairing_gen";
    private static final Object LOCK = new Object();

    private volatile Thread worker;

    private static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    static boolean shouldClearAfterFailure(Throwable failure) {
        return (failure instanceof ChatConnection.Failure denied && StudyLifecycle.startRejected(denied.code))
                || failure instanceof ChatConnection.Corrupt;
    }

    static boolean enqueueStop(Context context, String studyId) {
        if (studyId == null || studyId.isBlank()) return false;
        Context app = context.getApplicationContext();
        String pairingGen = ChatConnection.ensureLegacyPairingGen(app);
        if (pairingGen.isEmpty()) return false;
        synchronized (LOCK) {
            prefs(app).edit()
                    .putString(KEY_STUDY_ID, studyId)
                    .putString(KEY_PAIRING_GEN, pairingGen)
                    .commit();
            var scheduler = app.getSystemService(JobScheduler.class);
            if (scheduler == null) return false;
            var component = new ComponentName(app, StudyStopSyncJob.class);
            var info = new JobInfo.Builder(JOB_ID, component)
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                    .setMinimumLatency(0L)
                    .setBackoffCriteria(10_000L, JobInfo.BACKOFF_POLICY_EXPONENTIAL)
                    .setPersisted(true)
                    .build();
            return scheduler.schedule(info) == JobScheduler.RESULT_SUCCESS;
        }
    }

    static void clearPendingIfMatches(Context context, String studyId) {
        clearPendingIfMatches(context, studyId, null);
    }

    /** P2-10：在 LOCK 内按 (studyId, pairingGen) 条件清除并同步取消 Job，防止旧任务误清重配后的新任务。 */
    static void clearPendingIfMatches(Context context, String studyId, String expectedGen) {
        if (studyId == null || studyId.isBlank()) return;
        Context app = context.getApplicationContext();
        synchronized (LOCK) {
            var p = prefs(app);
            boolean idMatches = studyId.equals(p.getString(KEY_STUDY_ID, ""));
            boolean genMatches = expectedGen == null || expectedGen.equals(p.getString(KEY_PAIRING_GEN, ""));
            if (idMatches && genMatches) {
                p.edit().remove(KEY_STUDY_ID).remove(KEY_PAIRING_GEN).commit();
                var scheduler = app.getSystemService(JobScheduler.class);
                if (scheduler != null) scheduler.cancel(JOB_ID);
            }
        }
    }

    static void clearPending(Context context) {
        Context app = context.getApplicationContext();
        synchronized (LOCK) {
            prefs(app).edit().remove(KEY_STUDY_ID).remove(KEY_PAIRING_GEN).commit();
            var scheduler = app.getSystemService(JobScheduler.class);
            if (scheduler != null) scheduler.cancel(JOB_ID);
        }
    }

    @Override
    public boolean onStartJob(JobParameters params) {
        Context app = getApplicationContext();
        String pendingId;
        String pendingGen;
        synchronized (LOCK) {
            var p = prefs(app);
            pendingId = p.getString(KEY_STUDY_ID, "");
            pendingGen = p.getString(KEY_PAIRING_GEN, "");
        }
        if (pendingId.isEmpty() || pendingGen.isEmpty()) return false;
        if (!pendingGen.equals(ChatConnection.activePairingGen(app))) {
            clearPendingIfMatches(app, pendingId, pendingGen);
            return false;
        }
        Thread current = new Thread(() -> {
            boolean retry = false;
            try {
                if (!pendingGen.equals(ChatConnection.activePairingGen(app))) {
                    clearPendingIfMatches(app, pendingId, pendingGen);
                    return;
                }
                var connection = ChatConnection.load(app);
                if (connection == null) {
                    clearPendingIfMatches(app, pendingId, pendingGen);
                    return;
                }
                var body = new JSONObject().put("id", pendingId).put("status", "stopped");
                connection.callWhileAuthorized(
                        "study",
                        body,
                        () -> pendingGen.equals(ChatConnection.activePairingGen(app))
                );
                clearPendingIfMatches(app, pendingId, pendingGen);
                clearLocallyStartedIfMatches(app, pendingId);
            } catch (Exception failure) {
                if (!pendingGen.equals(ChatConnection.activePairingGen(app)) || shouldClearAfterFailure(failure)) {
                    clearPendingIfMatches(app, pendingId, pendingGen);
                    clearLocallyStartedIfMatches(app, pendingId);
                } else {
                    retry = true;
                }
            } finally {
                if (worker == Thread.currentThread()) {
                    worker = null;
                    jobFinished(params, retry);
                }
            }
        }, "study-stop-sync");
        worker = current;
        current.start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        Thread running = worker;
        worker = null;
        if (running != null) running.interrupt();
        synchronized (LOCK) {
            return !prefs(getApplicationContext()).getString(KEY_STUDY_ID, "").isEmpty();
        }
    }

    static void clearLocallyStartedIfMatches(Context app, String studyId) {
        if (studyId == null || studyId.isEmpty()) return;
        var panelPrefs = app.getSharedPreferences("study_panel", Context.MODE_PRIVATE);
        if (studyId.equals(panelPrefs.getString("locally_started", ""))) {
            panelPrefs.edit().remove("locally_started").apply();
        }
    }
}
