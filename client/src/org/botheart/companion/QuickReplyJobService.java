package org.botheart.companion;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.SharedPreferences;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * 持久化通知栏快捷回复执行器（#03）：
 * 将 POST /companion/v1/chat 从 BroadcastReceiver.goAsync() 迁移至 JobService，
 * 避免 10 秒广播 ANR 窗口截断长回复，并在解绑/重配时随 pairing_gen 一起清空。
 */
public final class QuickReplyJobService extends JobService {
    static final int JOB_ID = 755;
    private static final String PREFS = "quick_reply_queue";
    private static final String KEY_ITEMS = "items";
    private static final int MAX_QUEUE = 16;
    private static final Object QUEUE_LOCK = new Object();

    private volatile Thread worker;

    record PendingReply(String requestId, String pairingGen, String scope, String text, long createdAt) {}

    static String encodeQueue(List<PendingReply> items) {
        var array = new JSONArray();
        for (PendingReply item : items) {
            try {
                array.put(new JSONObject()
                        .put("request_id", item.requestId())
                        .put("pairing_gen", item.pairingGen())
                        .put("scope", item.scope())
                        .put("text", item.text())
                        .put("created_at", item.createdAt()));
            } catch (Exception ignored) { }
        }
        return array.toString();
    }

    static List<PendingReply> decodeQueue(String raw) {
        var list = new ArrayList<PendingReply>();
        if (raw == null || raw.isBlank()) return list;
        try {
            var array = new JSONArray(raw);
            for (int i = 0; i < array.length(); i++) {
                var obj = array.optJSONObject(i);
                if (obj == null) continue;
                String requestId = obj.optString("request_id", "").trim();
                String pairingGen = obj.optString("pairing_gen", "").trim();
                String scope = obj.optString("scope", "").trim();
                String text = obj.optString("text", "");
                long createdAt = obj.optLong("created_at", 0L);
                if (!requestId.isEmpty() && !pairingGen.isEmpty() && !scope.isEmpty() && !text.isBlank()) {
                    list.add(new PendingReply(requestId, pairingGen, scope, text, createdAt));
                }
            }
        } catch (Exception ignored) { }
        return list;
    }

    private static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    static boolean enqueue(Context context, String pairingGen, String scope, String text) {
        if (pairingGen == null || pairingGen.isBlank()
                || scope == null || scope.isBlank()
                || text == null || text.isBlank()) {
            return false;
        }
        Context app = context.getApplicationContext();
        String requestId = UUID.randomUUID().toString();
        synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
            if (!pairingGen.equals(ChatConnection.activePairingGen(app))) {
                ChatReplyReceiver.cancelOnlyIfUnpaired(app);
                return false;
            }
            synchronized (QUEUE_LOCK) {
                var items = decodeQueue(prefs(app).getString(KEY_ITEMS, ""));
                while (items.size() >= MAX_QUEUE) {
                    items.remove(0);
                }
                items.add(new PendingReply(requestId, pairingGen, scope, text, System.currentTimeMillis()));
                prefs(app).edit().putString(KEY_ITEMS, encodeQueue(items)).commit();
            }
        }
        ChatReplyReceiver.notifyState(app, pairingGen, scope, text, "正在等待回复…", true);
        return schedule(app);
    }

    private static boolean schedule(Context app) {
        var scheduler = app.getSystemService(JobScheduler.class);
        if (scheduler == null) return false;
        var component = new ComponentName(app, QuickReplyJobService.class);
        var info = new JobInfo.Builder(JOB_ID, component)
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setMinimumLatency(0L)
                .setBackoffCriteria(5_000L, JobInfo.BACKOFF_POLICY_EXPONENTIAL)
                .build();
        return scheduler.schedule(info) == JobScheduler.RESULT_SUCCESS;
    }

    /** 必须在 ChatConnection.PAIRING_NOTIFY_LOCK 内或解绑时调用。 */
    static void clearQueuedAndCancelLocked(Context context) {
        Context app = context.getApplicationContext();
        synchronized (QUEUE_LOCK) {
            prefs(app).edit().remove(KEY_ITEMS).commit();
        }
        var scheduler = app.getSystemService(JobScheduler.class);
        if (scheduler != null) scheduler.cancel(JOB_ID);
    }

    private static PendingReply popNext(Context app) {
        synchronized (QUEUE_LOCK) {
            var items = decodeQueue(prefs(app).getString(KEY_ITEMS, ""));
            if (items.isEmpty()) return null;
            PendingReply next = items.remove(0);
            prefs(app).edit().putString(KEY_ITEMS, encodeQueue(items)).commit();
            return next;
        }
    }

    private static boolean hasQueued(Context app) {
        synchronized (QUEUE_LOCK) {
            return !decodeQueue(prefs(app).getString(KEY_ITEMS, "")).isEmpty();
        }
    }

    @Override
    public boolean onStartJob(JobParameters params) {
        Context app = getApplicationContext();
        if (!hasQueued(app)) return false;
        Thread current = new Thread(() -> {
            try {
                while (!Thread.currentThread().isInterrupted()) {
                    PendingReply item = popNext(app);
                    if (item == null) break;
                    processOne(app, item);
                }
            } finally {
                boolean reschedule = Thread.currentThread().isInterrupted() && hasQueued(app);
                if (worker == Thread.currentThread()) worker = null;
                jobFinished(params, reschedule);
            }
        }, "quick-reply-job");
        worker = current;
        current.start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        Thread running = worker;
        worker = null;
        if (running != null) running.interrupt();
        return hasQueued(getApplicationContext());
    }

    private static void processOne(Context app, PendingReply item) {
        try {
            if (!ChatReplyReceiver.stillMatches(app, item.pairingGen(), item.scope())) {
                ChatReplyReceiver.cancelOnlyIfUnpaired(app);
                return;
            }
            var connection = ChatConnection.load(app);
            if (connection == null
                    || !item.scope().equals(connection.scope())
                    || !item.pairingGen().equals(ChatConnection.activePairingGen(app))) {
                ChatReplyReceiver.cancelOnlyIfUnpaired(app);
                return;
            }
            var body = new JSONObject()
                    .put("text", item.text())
                    .put("request_id", item.requestId());
            var response = connection.call("POST", "chat", body);
            if (!ChatReplyReceiver.stillMatches(app, item.pairingGen(), item.scope())) {
                ChatReplyReceiver.cancelOnlyIfUnpaired(app);
                return;
            }
            String display = ChatReplyReceiver.formatQuickReplyOutcome(item.requestId(), response);
            ChatReplyReceiver.notifyState(app, item.pairingGen(), item.scope(), item.text(), display, false);
            ChatSession.notifyExternalMessage();
        } catch (Exception error) {
            if (!ChatReplyReceiver.stillMatches(app, item.pairingGen(), item.scope())) {
                ChatReplyReceiver.cancelOnlyIfUnpaired(app);
                return;
            }
            String hint = (error instanceof ChatConnection.NotSent)
                    ? "网络不可用，消息未发送，请打开 BotHeart 重试。"
                    : "发送结果未明，请打开 BotHeart 刷新确认，避免重复发送。";
            ChatReplyReceiver.notifyState(app, item.pairingGen(), item.scope(), item.text(), hint, true);
        }
    }
}
