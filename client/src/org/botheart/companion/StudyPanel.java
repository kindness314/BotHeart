package org.botheart.companion;

import android.app.Activity;
import android.content.SharedPreferences;
import java.util.Set;
import java.util.concurrent.Executors;
import org.json.JSONObject;

final class StudyPanel {
    private final Activity activity;
    private final Runnable openSettings;
    private final java.util.concurrent.ExecutorService worker = Executors.newSingleThreadExecutor();
    private final SharedPreferences options;
    private final FocusStore monitoring;
    private final SharedPreferences.OnSharedPreferenceChangeListener changed = (prefs, key) -> {
        if (FocusStore.STUDY_STATUS_KEY.equals(key)) sync();
    };
    private ChatConnection connection;
    private StudyTask task;
    private StudyTask preparing;
    private String requested;
    private boolean loading;
    private boolean reporting;
    private boolean unavailable;
    private boolean startFailedPrompt;
    private Runnable observer = () -> {};
    private int taskVersion;

    StudyPanel(Activity activity, Runnable openSettings) {
        this.activity = activity;
        this.openSettings = openSettings;
        options = activity.getSharedPreferences("study_panel", Activity.MODE_PRIVATE);
        monitoring = new FocusStore(activity);
        monitoring.prefs.registerOnSharedPreferenceChangeListener(changed);
    }

    void observe(Runnable observer) { this.observer = observer; }
    StudyTask currentTask() { return task; }
    boolean isLoading() { return loading; }
    boolean isReporting() { return reporting || preparing != null || requested != null; }
    boolean isUnavailable() { return unavailable; }
    boolean isStartFailedPrompt() { return startFailedPrompt; }
    void dismissStartFailedPrompt() {
        if (startFailedPrompt) {
            startFailedPrompt = false;
            observer.run();
        }
    }

    void connect(ChatConnection next) {
        if (java.util.Objects.equals(next, connection)) return;
        String abandoned = requested;
        connection = next;
        task = null;
        requested = null;
        preparing = null;
        loading = false;
        unavailable = false;
        reporting = false;
        stopLocal(abandoned);
        if (next != null) refresh();
        else observer.run();
    }

    void received(StudyTask sent) {
        if (sent == null || !sent.pending() || !sent.source().equals("app")) return;
        accept(sent);
    }

    void acceptedExam(ChatConnection from, StudyTask selected) {
        if (java.util.Objects.equals(from, connection) && selected.pending()) accept(selected);
    }

    private void accept(StudyTask pending) {
        task = pending;
        taskVersion++;
        if (activity.hasWindowFocus()) start(pending);
        else toast("复习任务待开启，可从左侧栏开始检测");
        observer.run();
    }

    void startCurrent() {
        if (task != null) start(task);
    }

    void resumeLocal() {
        String id = monitoring.studyId();
        if (id != null && StudyLifecycle.canRestore(monitoring.studyStatus())) {
            start(new StudyTask(id, monitoring.studySubject(), monitoring.studyEnd(), "started", ""));
        }
    }

    void endRemote() {
        var current = connection;
        var ending = task;
        if (current == null || ending == null || !ending.startable() || loading || isReporting()) return;
        reporting = true;
        observer.run();
        worker.execute(() -> {
            try {
                var saved = update(current, ending.id(), "stopped");
                activity.runOnUiThread(() -> {
                    if (activity.isDestroyed() || current != connection) return;
                    reporting = false;
                    unavailable = false;
                    if (task != null && task.id().equals(saved.id())) {
                        task = saved;
                        taskVersion++;
                    }
                    sync();
                });
            } catch (Exception failure) {
                activity.runOnUiThread(() -> {
                    if (activity.isDestroyed() || current != connection) return;
                    reporting = false;
                    unavailable = true;
                    toast(ending.pending() ? "暂时无法取消复习任务，正在重新检查。" : "暂时无法结束复习任务，正在重新检查。");
                    refresh();
                });
            }
        });
    }

    void refresh() {
        if (connection == null || loading) return;
        var current = connection;
        loading = true;
        int version = taskVersion;
        observer.run();
        worker.execute(() -> {
            StudyTask found = null;
            boolean failed = false;
            try {
                found = readCurrent(current);
            } catch (Exception unavailable) {
                failed = true;
            }
            var result = found;
            var unavailable = failed;
            activity.runOnUiThread(() -> {
                if (activity.isDestroyed() || current != connection) return;
                loading = false;
                this.unavailable = unavailable;
                if (!unavailable && version == taskVersion) applyRemote(result);
                sync();
            });
        });
    }

    private void start(StudyTask candidate) {
        var current = connection;
        if (current == null || isReporting() || !candidate.startable() || candidate.id().equals(StudyMonitor.activeId(activity))) return;
        preparing = candidate;
        observer.run();
        int version = taskVersion;
        worker.execute(() -> {
            Set<String> exemptions;
            try {
                exemptions = monitoring.studyExemptions();
            } catch (RuntimeException unavailable) {
                android.util.Log.w("StudyPanel", "Unable to read study exemptions");
                activity.runOnUiThread(() -> prepared(candidate, version, null, null, false));
                return;
            }
            try {
                var latest = readCurrent(current);
                activity.runOnUiThread(() -> prepared(candidate, version, exemptions, latest, false));
            } catch (Exception failure) {
                activity.runOnUiThread(() -> prepared(candidate, version, exemptions, null, true));
            }
        });
    }

    private void prepared(StudyTask candidate, int version, Set<String> exemptions, StudyTask latest, boolean lookupFailed) {
        if (activity.isFinishing() || activity.isDestroyed() || preparing != candidate) return;
        if (version != taskVersion && (task == null || !task.id().equals(candidate.id()))) {
            preparing = null;
            observer.run();
            return;
        }
        if (lookupFailed) {
            preparing = null;
            unavailable = true;
            toast("暂时无法核对复习任务，请重试。");
            observer.run();
            return;
        }
        if (exemptions != null) {
            unavailable = false;
            applyRemote(latest);
        }
        preparing = null;
        if (exemptions != null && (latest == null || !StudyLifecycle.canConfirmStart(candidate.id(), latest.id(),
                latest.status(), latest.endsAt(), System.currentTimeMillis()))) {
            toast("复习任务已变更，请查看当前任务。");
            observer.run();
            return;
        }
        requested = candidate.id();
        if (exemptions == null || !StudyMonitor.start(activity, latest.id(), latest.subject(), latest.endsAt(), exemptions)) {
            requested = null;
            startFailedPrompt = true;
            observer.run();
        } else sync();
    }

    private void applyRemote(StudyTask latest) {
        task = latest;
        taskVersion++;
        if (StudyLifecycle.shouldStopLocal(monitoring.studyStatus(), monitoring.studyId(), monitoring.studyEnd(),
                System.currentTimeMillis(), latest == null ? null : latest.id(), latest == null ? null : latest.status())) {
            StudyStopSyncJob.clearLocallyStartedIfMatches(activity, monitoring.studyId());
            FocusService.stopStudyFromRemote(activity);
        }
    }

    private void confirmRequested(String id) {
        if (!id.equals(requested)) return;
        requested = null;
        if (id.equals(StudyMonitor.activeId(activity))) toast("复习检测已开始");
    }

    private void sync() {
        observer.run();
        if (connection == null || activity.isDestroyed()) return;
        String localStatus = monitoring.studyStatus();
        String localId = monitoring.studyId();
        if (preparing != null && preparing.id().equals(localId) && FocusStore.STOPPED.equals(localStatus)) {
            preparing = null;
        }
        var active = StudyMonitor.activeId(activity);
        if (requested != null && !requested.equals(active) && !FocusStore.PENDING.equals(localStatus)) {
            requested = null;
        }
        String id = options.getString("locally_started", "");
        if (task == null) return;
        if (task.status().equals("stopped")) {
            if (task.id().equals(id)) options.edit().remove("locally_started").apply();
            if (task.id().equals(localId) && StudyLifecycle.canRestore(localStatus)) FocusService.stopStudyFromRemote(activity);
            return;
        }
        if (reporting || preparing != null || loading) return;
        if (task.id().equals(active) && !task.id().equals(id)) {
            options.edit().putString("locally_started", task.id()).apply();
            id = task.id();
        }
        if (!id.equals(task.id())) return;
        boolean stopped = StudyLifecycle.shouldReportStopped(localStatus, localId, id);
        if (stopped && task.status().equals("pending") && !monitoring.studyAcknowledged()) {
            options.edit().remove("locally_started").apply();
            return;
        }
        if (!stopped && (!id.equals(active) || task.status().equals("started") && !id.equals(requested))) return;
        var current = connection;
        String status = stopped ? "stopped" : "started";
        String taskId = id;
        reporting = true;
        observer.run();
        worker.execute(() -> {
            try {
                var saved = status.equals("started") ? acknowledgeStart(current, taskId) : update(current, taskId, status);
                if (status.equals("stopped")) StudyStopSyncJob.clearPendingIfMatches(activity, taskId);
                activity.runOnUiThread(() -> {
                    if (status.equals("started")) monitoring.confirmStudy(taskId);
                    if (activity.isDestroyed() || current != connection) return;
                    reporting = false;
                    if (task != null && saved.id().equals(task.id())) {
                        task = saved;
                        taskVersion++;
                    }
                    unavailable = false;
                    if (status.equals("started")) confirmRequested(taskId);
                    sync();
                });
            } catch (Exception failure) {
                activity.runOnUiThread(() -> {
                    boolean starting = status.equals("started");
                    boolean rejected = failure instanceof ChatConnection.Failure denied && StudyLifecycle.startRejected(denied.code);
                    boolean attached = !activity.isDestroyed() && current == connection;
                    if (attached) {
                        reporting = false;
                        unavailable = true;
                        if (starting && task != null && taskId.equals(task.id())) {
                            task = null;
                            taskVersion++;
                        }
                        if (starting && taskId.equals(requested)) requested = null;
                    }
                    if (starting) {
                        if (rejected && taskId.equals(options.getString("locally_started", ""))) {
                            options.edit().remove("locally_started").apply();
                        }
                        stopLocal(taskId);
                    }
                    if (!attached) return;
                    if (starting) {
                        if (rejected) {
                            toast("复习任务已变更，本机检测已停止。");
                        } else {
                            toast("无法确认复习任务，本机检测已停止，请重试。");
                        }
                        refresh();
                    } else {
                        observer.run();
                    }
                });
            }
        });
    }

    private void stopLocal(String taskId) {
        if (taskId != null && taskId.equals(monitoring.studyId())) FocusService.stopStudyFromRemote(activity);
    }

    private static StudyTask acknowledgeStart(ChatConnection current, String taskId) throws Exception {
        try {
            return update(current, taskId, "started");
        } catch (Exception failure) {
            if (failure instanceof ChatConnection.Failure denied && StudyLifecycle.startRejected(denied.code)) throw failure;
            // A lost response may follow a successful commit. Keep monitoring if that commit is confirmed.
            var latest = readCurrent(current);
            if (latest != null && latest.status().equals("started") && taskId.equals(latest.id()) && latest.startable()) return latest;
            throw failure;
        }
    }

    private static StudyTask readCurrent(ChatConnection current) throws Exception {
        return StudyTask.parse(current.call("GET", "study", null).optJSONObject("study"));
    }

    private static StudyTask update(ChatConnection current, String id, String status) throws Exception {
        var body = new JSONObject().put("id", id).put("status", status);
        var saved = StudyTask.parse(current.call("POST", "study", body).optJSONObject("study"));
        if (saved == null || !id.equals(saved.id()) || !status.equals(saved.status())) {
            throw new java.io.IOException("Unexpected study acknowledgement");
        }
        return saved;
    }

    private void toast(String text) { android.widget.Toast.makeText(activity, text, android.widget.Toast.LENGTH_SHORT).show(); }

    void close() {
        String abandoned = reporting ? null : requested;
        connection = null;
        preparing = null;
        observer = () -> {};
        monitoring.prefs.unregisterOnSharedPreferenceChangeListener(changed);
        stopLocal(abandoned);
        worker.shutdown();
    }
}
