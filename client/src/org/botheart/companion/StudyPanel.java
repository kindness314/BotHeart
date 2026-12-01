package org.botheart.companion;

import android.app.Activity;
import android.app.AlertDialog;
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
    boolean isReporting() { return reporting || preparing != null; }
    boolean isUnavailable() { return unavailable; }

    void connect(ChatConnection next) {
        if (java.util.Objects.equals(next, connection)) return;
        connection = next;
        task = null;
        requested = null;
        preparing = null;
        loading = false;
        unavailable = false;
        reporting = false;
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
                found = StudyTask.parse(current.call("GET", "study", null).optJSONObject("study"));
            } catch (Exception unavailable) {
                failed = true;
            }
            var result = found;
            var unavailable = failed;
            activity.runOnUiThread(() -> {
                if (activity.isDestroyed() || current != connection) return;
                loading = false;
                this.unavailable = unavailable;
                if (!unavailable && version == taskVersion) task = result;
                sync();
            });
        });
    }

    private void start(StudyTask candidate) {
        if (isReporting() || !candidate.startable() || candidate.id().equals(requested)
                || candidate.id().equals(StudyMonitor.activeId(activity))) return;
        preparing = candidate;
        observer.run();
        worker.execute(() -> {
            Set<String> exemptions;
            try {
                exemptions = monitoring.studyExemptions();
            } catch (RuntimeException unavailable) {
                android.util.Log.w("StudyPanel", "Unable to read study exemptions");
                activity.runOnUiThread(() -> prepared(candidate, null));
                return;
            }
            activity.runOnUiThread(() -> prepared(candidate, exemptions));
        });
    }

    private void prepared(StudyTask candidate, Set<String> exemptions) {
        if (activity.isFinishing() || activity.isDestroyed() || preparing != candidate) return;
        preparing = null;
        if (task == null || !candidate.id().equals(task.id()) || !task.startable()) {
            observer.run();
            return;
        }
        requested = candidate.id();
        if (exemptions == null || !StudyMonitor.start(activity, candidate.id(), candidate.subject(), candidate.endsAt(), exemptions)) {
            requested = null;
            new AlertDialog.Builder(activity).setTitle("检测还未开始")
                    .setMessage("请检查使用情况访问、通知权限和考试剩余时间，再开始检测。")
                    .setPositiveButton("检测设置", (d, w) -> openSettings.run()).setNegativeButton("稍后", null).show();
            observer.run();
        } else sync();
    }

    private void sync() {
        observer.run();
        if (connection == null || activity.isDestroyed()) return;
        String localStatus = monitoring.studyStatus();
        var active = StudyMonitor.activeId(activity);
        if (requested != null && requested.equals(active)) {
            options.edit().putString("locally_started", requested).apply();
            requested = null;
            toast("复习检测已开始");
        } else if (requested != null && !FocusStore.PENDING.equals(localStatus)) {
            requested = null;
        }
        String id = options.getString("locally_started", "");
        if (task == null) return;
        String localId = monitoring.studyId();
        if (task.status().equals("stopped")) {
            if (task.id().equals(id)) options.edit().remove("locally_started").apply();
            if (task.id().equals(localId) && StudyLifecycle.canRestore(localStatus)) StudyMonitor.stop(activity);
            return;
        }
        if (reporting) return;
        if (task.id().equals(active) && !task.id().equals(id)) {
            options.edit().putString("locally_started", task.id()).apply();
            id = task.id();
        }
        if (!id.equals(task.id())) return;
        boolean stopped = StudyLifecycle.shouldReportStopped(localStatus, localId, id);
        if (!stopped && (!id.equals(active) || task.status().equals("started"))) return;
        var current = connection;
        boolean pending = task.status().equals("pending");
        String taskId = id;
        reporting = true;
        observer.run();
        worker.execute(() -> {
            try {
                StudyTask result = null;
                if (pending) result = update(current, taskId, "started");
                if (stopped) result = update(current, taskId, "stopped");
                var saved = result;
                activity.runOnUiThread(() -> {
                    if (activity.isDestroyed() || current != connection) return;
                    reporting = false;
                    if (task != null && saved.id().equals(task.id())) {
                        task = saved;
                        taskVersion++;
                    }
                    sync();
                });
            } catch (Exception unavailable) {
                android.util.Log.d("StudyPanel", "Device study status will be checked again on refresh");
                activity.runOnUiThread(() -> {
                    if (activity.isDestroyed() || current != connection) return;
                    reporting = false;
                    observer.run();
                });
            }
        });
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
        connection = null;
        preparing = null;
        observer = () -> {};
        monitoring.prefs.unregisterOnSharedPreferenceChangeListener(changed);
        worker.shutdownNow();
    }
}
