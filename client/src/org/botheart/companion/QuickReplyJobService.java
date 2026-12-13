package org.botheart.companion;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.SharedPreferences;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * 持久化通知栏快捷回复执行器（#03 / P1-02 / P2-01）：
 * - 发送前持久化 dispatched=true，仅在 commit() 返回 true 且登记 diskConfirmedDispatched 后才允许发送；
 * - commit() 失败时同步回滚 SharedPreferences 内存快照，防止同进程重试凭脏内存绕过持久化或丢失队列；
 * - 区分明确解绑/代际不匹配与临时凭据读取异常，并在 callWhileAuthorized 回调中保留临时状态不消耗重试；
 * - 统一 PAIRING_NOTIFY_LOCK → RUN_LOCK 锁序，阻止已停止 Worker 覆盖通知。
 */
public final class QuickReplyJobService extends JobService {
    static final int JOB_ID = 755;
    private static final String PREFS = "quick_reply_queue";
    private static final String KEY_ITEMS = "items";
    private static final String KEY_UNCONFIRMED = "unconfirmed_items";
    static final int MAX_QUEUE = 16;
    static final int MAX_UNCONFIRMED = 32;
    static final int MAX_ATTEMPTS = 2;
    private static final Object QUEUE_LOCK = new Object();
    private static final Object RUN_LOCK = new Object();

    private static volatile Thread activeWorker;
    private static long runSeq = 0L;
    private static long activeRunGen = 0L;
    /** 仅记录本进程内已确认磁盘 commit() 成功的 dispatched 请求，禁止凭失败后的脏内存绕过落盘校验（P1-02）。 */
    private static final Set<String> DISK_CONFIRMED_DISPATCHED = new HashSet<>();

    /** 可单测的队列存储抽象，用于在纯 JVM 单测中模拟 SharedPreferences commit() 内存已改但磁盘失败的场景。 */
    interface QueueStorage {
        String getItems();
        String getUnconfirmed();
        boolean commitItems(String itemsJson);
        boolean commitItemsAndUnconfirmed(String itemsJson, String unconfirmedJson);
    }

    private static QueueStorage prefsStorage(Context context) {
        var p = prefs(context);
        return new QueueStorage() {
            @Override public String getItems() { return p.getString(KEY_ITEMS, ""); }
            @Override public String getUnconfirmed() { return p.getString(KEY_UNCONFIRMED, ""); }
            @Override public boolean commitItems(String itemsJson) {
                return p.edit().putString(KEY_ITEMS, itemsJson).commit();
            }
            @Override public boolean commitItemsAndUnconfirmed(String itemsJson, String unconfirmedJson) {
                return p.edit()
                        .putString(KEY_ITEMS, itemsJson)
                        .putString(KEY_UNCONFIRMED, unconfirmedJson)
                        .commit();
            }
        };
    }

    record PendingReply(
            String requestId,
            String pairingGen,
            String scope,
            String text,
            long createdAt,
            int attempts,
            boolean dispatched
    ) {
        PendingReply(String requestId, String pairingGen, String scope, String text, long createdAt) {
            this(requestId, pairingGen, scope, text, createdAt, 0, false);
        }

        PendingReply(String requestId, String pairingGen, String scope, String text, long createdAt, int attempts) {
            this(requestId, pairingGen, scope, text, createdAt, attempts, attempts > 0);
        }

        PendingReply markedDispatched() {
            return new PendingReply(requestId, pairingGen, scope, text, createdAt, attempts, true);
        }

        PendingReply withAttemptIncremented() {
            return new PendingReply(requestId, pairingGen, scope, text, createdAt, attempts + 1, true);
        }
    }

    static boolean isTerminalReceipt(ChatReceipt outcome) {
        return outcome == ChatReceipt.COMPLETED
                || outcome == ChatReceipt.ACCEPTED
                || outcome == ChatReceipt.REJECTED;
    }

    static String errorHintForNotSent(int priorAttempts, boolean everDispatched) {
        return (!everDispatched && priorAttempts == 0)
                ? "网络不可用，消息未发送，请打开 BotHeart 重试。"
                : "发送结果未明，请打开 BotHeart 刷新确认，避免重复发送。";
    }

    static String errorHintForNotSent(int priorAttempts) {
        return errorHintForNotSent(priorAttempts, priorAttempts > 0);
    }

    static String encodeQueue(List<PendingReply> items) {
        var array = new JSONArray();
        for (PendingReply item : items) {
            try {
                array.put(new JSONObject()
                        .put("request_id", item.requestId())
                        .put("pairing_gen", item.pairingGen())
                        .put("scope", item.scope())
                        .put("text", item.text())
                        .put("created_at", item.createdAt())
                        .put("attempts", item.attempts())
                        .put("dispatched", item.dispatched()));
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
                int attempts = Math.max(0, obj.optInt("attempts", 0));
                boolean dispatched = obj.optBoolean("dispatched", attempts > 0);
                if (!requestId.isEmpty() && !pairingGen.isEmpty() && !scope.isEmpty() && !text.isBlank()) {
                    list.add(new PendingReply(requestId, pairingGen, scope, text, createdAt, attempts, dispatched));
                }
            }
        } catch (Exception ignored) { }
        return list;
    }

    /**
     * P1-02 核心持久化状态机（纯函数可单测）：
     * 即使 SharedPreferences.commit() 已修改进程内存但磁盘落盘失败，也会回滚内存快照并拒绝放行发送，
     * 直到 commit() 明确返回 true 并登记至 diskConfirmed 集合。
     */
    static boolean persistMarkDispatched(QueueStorage storage, Set<String> diskConfirmed, String requestId) {
        String beforeRaw = storage.getItems();
        var items = decodeQueue(beforeRaw);
        int idx = -1;
        for (int i = 0; i < items.size(); i++) {
            if (requestId.equals(items.get(i).requestId())) {
                idx = i;
                break;
            }
        }
        if (idx < 0) return false;
        if (items.get(idx).dispatched() && diskConfirmed.contains(requestId)) {
            return true;
        }
        items.set(idx, items.get(idx).markedDispatched());
        if (storage.commitItems(encodeQueue(items))) {
            diskConfirmed.add(requestId);
            return true;
        }
        // commit() 失败后回滚 SharedPreferences 内存视图，确保下次同进程重试不会误以为已落盘
        storage.commitItems(beforeRaw == null ? "" : beforeRaw);
        diskConfirmed.remove(requestId);
        return false;
    }

    /**
     * P1-02 核心未确认转移状态机（纯函数可单测）：
     * 若转移 commit() 失败，立即将活动队列与未确认表内存回滚至快照，保证下一次 Job 仍能找到并重试转移。
     */
    static boolean persistParkUnconfirmed(QueueStorage storage, Set<String> diskConfirmed, PendingReply item) {
        String beforeItems = storage.getItems();
        String beforeUnconfirmed = storage.getUnconfirmed();
        var active = decodeQueue(beforeItems);
        active.removeIf(it -> item.requestId().equals(it.requestId()));
        var parked = decodeQueue(beforeUnconfirmed);
        parked.removeIf(it -> item.requestId().equals(it.requestId()));
        while (parked.size() >= MAX_UNCONFIRMED) {
            parked.remove(0);
        }
        parked.add(item.markedDispatched());
        if (storage.commitItemsAndUnconfirmed(encodeQueue(active), encodeQueue(parked))) {
            diskConfirmed.remove(item.requestId());
            return true;
        }
        // 回滚内存，确保 hasQueued() 仍为 true，原记录不会因内存已删而被跳过
        storage.commitItemsAndUnconfirmed(
                beforeItems == null ? "" : beforeItems,
                beforeUnconfirmed == null ? "" : beforeUnconfirmed
        );
        return false;
    }

    /**
     * P1-03 纯状态机（可单测）：清理配对失效/凭据损坏的队首消息。
     * 返回 true 表示删除落盘失败且当前运行仍有效，应退出消费循环并交由 JobScheduler 指数退避，防止磁盘满时无限空转。
     */
    static boolean persistCleanupInvalidItemOrBackoff(
            QueueStorage storage,
            Set<String> diskConfirmed,
            String requestId,
            boolean stillCurrentRun
    ) {
        String beforeRaw = storage.getItems();
        var items = decodeQueue(beforeRaw);
        if (!items.removeIf(it -> requestId.equals(it.requestId()))) {
            return false;
        }
        if (storage.commitItems(encodeQueue(items))) {
            diskConfirmed.remove(requestId);
            return false;
        }
        storage.commitItems(beforeRaw == null ? "" : beforeRaw);
        return stillCurrentRun;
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
        boolean needSchedule;
        synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
            if (!pairingGen.equals(ChatConnection.activePairingGen(app))) {
                ChatReplyReceiver.cancelOnlyIfUnpaired(app);
                return false;
            }
            synchronized (QUEUE_LOCK) {
                var items = decodeQueue(prefs(app).getString(KEY_ITEMS, ""));
                if (items.size() >= MAX_QUEUE) {
                    return false;
                }
                items.add(new PendingReply(requestId, pairingGen, scope, text, System.currentTimeMillis(), 0, false));
                prefs(app).edit().putString(KEY_ITEMS, encodeQueue(items)).apply();
            }
            synchronized (RUN_LOCK) {
                needSchedule = activeWorker == null;
            }
        }
        if (needSchedule) {
            if (!scheduleNowIfIdle(app)) {
                removeByRequestIdAsync(app, requestId);
                return false;
            }
        }
        ChatReplyReceiver.notifyState(app, pairingGen, scope, text, "正在等待回复…", true);
        return true;
    }

    private static boolean scheduleNowIfIdle(Context app) {
        synchronized (RUN_LOCK) {
            if (activeWorker != null) return true;
            return scheduleJobLocked(app);
        }
    }

    private static boolean scheduleJobLocked(Context app) {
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
        synchronized (RUN_LOCK) {
            activeRunGen = 0L;
            runSeq++;
            Thread running = activeWorker;
            activeWorker = null;
            if (running != null) running.interrupt();
            synchronized (QUEUE_LOCK) {
                DISK_CONFIRMED_DISPATCHED.clear();
                prefs(app).edit().remove(KEY_ITEMS).remove(KEY_UNCONFIRMED).commit();
            }
            var scheduler = app.getSystemService(JobScheduler.class);
            if (scheduler != null) scheduler.cancel(JOB_ID);
        }
    }

    private static boolean isCurrentRun(long myGen) {
        synchronized (RUN_LOCK) {
            return myGen != 0L && activeRunGen == myGen && activeWorker == Thread.currentThread();
        }
    }

    private static PendingReply peekNext(Context app) {
        synchronized (QUEUE_LOCK) {
            var items = decodeQueue(prefs(app).getString(KEY_ITEMS, ""));
            return items.isEmpty() ? null : items.get(0);
        }
    }

    private static void removeByRequestIdAsync(Context app, String requestId) {
        synchronized (QUEUE_LOCK) {
            DISK_CONFIRMED_DISPATCHED.remove(requestId);
            var items = decodeQueue(prefs(app).getString(KEY_ITEMS, ""));
            if (items.removeIf(it -> requestId.equals(it.requestId()))) {
                prefs(app).edit().putString(KEY_ITEMS, encodeQueue(items)).apply();
            }
        }
    }

    private static boolean removeByRequestIdIfRun(Context app, long myGen, String requestId) {
        synchronized (RUN_LOCK) {
            if (!isCurrentRun(myGen)) return false;
            synchronized (QUEUE_LOCK) {
                var p = prefs(app);
                String beforeRaw = p.getString(KEY_ITEMS, "");
                var items = decodeQueue(beforeRaw);
                boolean removed = items.removeIf(it -> requestId.equals(it.requestId()));
                if (!removed) return false;
                if (p.edit().putString(KEY_ITEMS, encodeQueue(items)).commit()) {
                    DISK_CONFIRMED_DISPATCHED.remove(requestId);
                    return true;
                }
                p.edit().putString(KEY_ITEMS, beforeRaw == null ? "" : beforeRaw).commit();
                return false;
            }
        }
    }

    private static boolean cleanupInvalidAndBackoffIfRun(Context app, long myGen, String requestId) {
        boolean shouldBackoff;
        synchronized (RUN_LOCK) {
            if (!isCurrentRun(myGen)) return false;
            synchronized (QUEUE_LOCK) {
                shouldBackoff = persistCleanupInvalidItemOrBackoff(
                        prefsStorage(app), DISK_CONFIRMED_DISPATCHED, requestId, true);
            }
        }
        ChatReplyReceiver.cancelOnlyIfUnpaired(app);
        return shouldBackoff && isCurrentRun(myGen);
    }

    private static boolean parkUnconfirmedIfRun(Context app, long myGen, PendingReply item) {
        synchronized (RUN_LOCK) {
            if (!isCurrentRun(myGen)) return false;
            synchronized (QUEUE_LOCK) {
                return persistParkUnconfirmed(prefsStorage(app), DISK_CONFIRMED_DISPATCHED, item);
            }
        }
    }

    private static boolean markDispatchedIfRun(Context app, long myGen, String requestId) {
        synchronized (RUN_LOCK) {
            if (!isCurrentRun(myGen)) return false;
            synchronized (QUEUE_LOCK) {
                return persistMarkDispatched(prefsStorage(app), DISK_CONFIRMED_DISPATCHED, requestId);
            }
        }
    }

    private static boolean bumpAttemptIfRun(Context app, long myGen, String requestId) {
        synchronized (RUN_LOCK) {
            if (!isCurrentRun(myGen)) return false;
            synchronized (QUEUE_LOCK) {
                var p = prefs(app);
                String beforeRaw = p.getString(KEY_ITEMS, "");
                var items = decodeQueue(beforeRaw);
                boolean changed = false;
                for (int i = 0; i < items.size(); i++) {
                    if (requestId.equals(items.get(i).requestId())) {
                        items.set(i, items.get(i).withAttemptIncremented());
                        changed = true;
                        break;
                    }
                }
                if (!changed) return false;
                if (p.edit().putString(KEY_ITEMS, encodeQueue(items)).commit()) {
                    return true;
                }
                p.edit().putString(KEY_ITEMS, beforeRaw == null ? "" : beforeRaw).commit();
                return false;
            }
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
        synchronized (RUN_LOCK) {
            if (activeWorker != null) return false;
            long myGen = ++runSeq;
            activeRunGen = myGen;
            Thread current = new Thread(() -> drainLoop(app, params, myGen), "quick-reply-job-" + myGen);
            activeWorker = current;
            current.start();
            return true;
        }
    }

    private void drainLoop(Context app, JobParameters params, long myGen) {
        boolean reschedule = false;
        try {
            while (!Thread.currentThread().isInterrupted() && isCurrentRun(myGen)) {
                PendingReply item = peekNext(app);
                if (item == null) break;
                boolean shouldRetryLater = processOne(app, myGen, item);
                if (shouldRetryLater) {
                    reschedule = true;
                    break;
                }
            }
        } finally {
            boolean own;
            synchronized (RUN_LOCK) {
                own = activeRunGen == myGen && activeWorker == Thread.currentThread();
                if (own) {
                    if (!reschedule && hasQueued(app)) {
                        reschedule = true;
                    }
                    activeWorker = null;
                    activeRunGen = 0L;
                }
            }
            if (own) {
                jobFinished(params, reschedule);
                if (!reschedule) {
                    synchronized (RUN_LOCK) {
                        if (activeWorker == null && hasQueued(app)) {
                            scheduleJobLocked(app);
                        }
                    }
                }
            }
        }
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        // P2-01：与 notifyStateIf / clearQueuedAndCancelLocked 保持同一锁序 PAIRING_NOTIFY_LOCK → RUN_LOCK
        synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
            synchronized (RUN_LOCK) {
                activeRunGen = 0L;
                runSeq++;
                Thread running = activeWorker;
                activeWorker = null;
                if (running != null) running.interrupt();
            }
        }
        return hasQueued(getApplicationContext());
    }

    /** 返回 true 表示应保留队首并由 JobScheduler 稍后按同 request_id 重试。 */
    private static boolean processOne(Context app, long myGen, PendingReply item) {
        boolean wasDispatchedBeforeCall = item.dispatched();
        var authCallbackState = new AtomicReference<>(ChatReplyReceiver.MatchState.MATCH);
        try {
            if (!isCurrentRun(myGen)) return false;
            var preMatch = ChatReplyReceiver.checkMatchState(app, item.pairingGen(), item.scope());
            if (preMatch == ChatReplyReceiver.MatchState.MISMATCH) {
                return cleanupInvalidAndBackoffIfRun(app, myGen, item.requestId());
            }
            if (preMatch == ChatReplyReceiver.MatchState.TRANSIENT_ERROR) {
                return true;
            }
            ChatConnection connection;
            try {
                connection = ChatConnection.load(app);
            } catch (ChatConnection.Corrupt corrupt) {
                return cleanupInvalidAndBackoffIfRun(app, myGen, item.requestId());
            } catch (Exception transientLoad) {
                return true;
            }
            if (connection == null
                    || !item.scope().equals(connection.scope())
                    || !item.pairingGen().equals(ChatConnection.activePairingGen(app))) {
                return cleanupInvalidAndBackoffIfRun(app, myGen, item.requestId());
            }
            var body = new JSONObject()
                    .put("text", item.text())
                    .put("request_id", item.requestId());
            if (!markDispatchedIfRun(app, myGen, item.requestId())) {
                return isCurrentRun(myGen);
            }
            var response = connection.callWhileAuthorized(
                    "chat",
                    body,
                    () -> {
                        if (!isCurrentRun(myGen)) return false;
                        var st = ChatReplyReceiver.checkMatchState(app, item.pairingGen(), item.scope());
                        authCallbackState.set(st);
                        return st == ChatReplyReceiver.MatchState.MATCH;
                    }
            );
            if (!isCurrentRun(myGen)) return false;
            var postMatch = ChatReplyReceiver.checkMatchState(app, item.pairingGen(), item.scope());
            if (postMatch == ChatReplyReceiver.MatchState.MISMATCH) {
                return cleanupInvalidAndBackoffIfRun(app, myGen, item.requestId());
            }
            if (postMatch == ChatReplyReceiver.MatchState.TRANSIENT_ERROR) {
                return true;
            }
            ChatReceipt receipt = ChatReplyReceiver.resolveQuickReplyReceipt(item.requestId(), response);
            if (!isTerminalReceipt(receipt)) {
                if (item.attempts() + 1 < MAX_ATTEMPTS) {
                    bumpAttemptIfRun(app, myGen, item.requestId());
                    return true;
                }
                if (parkUnconfirmedIfRun(app, myGen, item)) {
                    ChatReplyReceiver.notifyStateIf(
                            app, item.pairingGen(), item.scope(), item.text(),
                            ChatReplyReceiver.formatQuickReplyOutcome(receipt, response), true,
                            () -> isCurrentRun(myGen));
                    return false;
                }
                return isCurrentRun(myGen);
            }
            if (removeByRequestIdIfRun(app, myGen, item.requestId())) {
                String display = ChatReplyReceiver.formatQuickReplyOutcome(receipt, response);
                ChatReplyReceiver.notifyStateIf(
                        app, item.pairingGen(), item.scope(), item.text(), display, false,
                        () -> isCurrentRun(myGen));
                ChatSession.notifyExternalMessage();
                return false;
            }
            return isCurrentRun(myGen);
        } catch (Exception error) {
            if (!isCurrentRun(myGen)) return false;
            // P2-01：若写前授权回调因临时凭据异常中止，直接安排重试而不消耗网络重试次数
            if (authCallbackState.get() == ChatReplyReceiver.MatchState.TRANSIENT_ERROR) {
                return true;
            }
            var errMatch = ChatReplyReceiver.checkMatchState(app, item.pairingGen(), item.scope());
            if (errMatch == ChatReplyReceiver.MatchState.MISMATCH) {
                return cleanupInvalidAndBackoffIfRun(app, myGen, item.requestId());
            }
            if (errMatch == ChatReplyReceiver.MatchState.TRANSIENT_ERROR) {
                return true;
            }
            if (error instanceof ChatConnection.NotSent) {
                if (!wasDispatchedBeforeCall && item.attempts() == 0) {
                    if (removeByRequestIdIfRun(app, myGen, item.requestId())) {
                        ChatReplyReceiver.notifyStateIf(
                                app, item.pairingGen(), item.scope(), item.text(),
                                errorHintForNotSent(0, false), true,
                                () -> isCurrentRun(myGen));
                        return false;
                    }
                    return isCurrentRun(myGen);
                } else if (parkUnconfirmedIfRun(app, myGen, item)) {
                    ChatReplyReceiver.notifyStateIf(
                            app, item.pairingGen(), item.scope(), item.text(),
                            errorHintForNotSent(item.attempts(), true), true,
                            () -> isCurrentRun(myGen));
                } else {
                    return isCurrentRun(myGen);
                }
                return false;
            }
            if (item.attempts() + 1 < MAX_ATTEMPTS) {
                bumpAttemptIfRun(app, myGen, item.requestId());
                return true;
            }
            if (parkUnconfirmedIfRun(app, myGen, item)) {
                ChatReplyReceiver.notifyStateIf(
                        app, item.pairingGen(), item.scope(), item.text(),
                        "发送结果未明，请打开 BotHeart 刷新确认，避免重复发送。", true,
                        () -> isCurrentRun(myGen));
                return false;
            }
            return isCurrentRun(myGen);
        }
    }
}
