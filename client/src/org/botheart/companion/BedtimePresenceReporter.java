package org.botheart.companion;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.util.Log;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.function.Consumer;
import org.json.JSONObject;

/**
 * 睡前 QQ 联动状态上报器：仅在睡前时段上报亮屏在用 / 持续息屏时间戳，不传任何应用明细。
 */
final class BedtimePresenceReporter {
    enum SleepReportResult { SUCCESS, OUTSIDE_WINDOW, UNPAIRED, FAILED }
    enum WakeReportResult { SUCCESS, UNPAIRED, FAILED }
    static final int SUPPRESS_AFTER_SEC = 600; // 10 分钟
    private static final long HEARTBEAT_MS = 10 * 60_000L;
    static final long PRE_WINDOW_GRACE_MS = 15 * 60_000L;
    private static final ExecutorService WORKER = Executors.newSingleThreadExecutor(r -> {
        var t = new Thread(r, "bedtime-presence");
        t.setDaemon(true);
        return t;
    });

    private record PendingReport(
            Context app,
            boolean enabled,
            boolean inUse,
            long screenOffSinceMs,
            int startMin,
            int endMin
    ) {}

    private static Boolean lastEnabled;
    private static Boolean lastInUse;
    private static long lastSentAtMs;
    private static long confirmedOffSinceMs;
    private static PendingReport pendingReport;
    private static boolean draining;
    private static PowerManager.WakeLock drainWakeLock;

    private BedtimePresenceReporter() {}

    static boolean inReportingWindow(BedtimeWindow window, long nowMs) {
        return window != null && nowMs >= window.start() - PRE_WINDOW_GRACE_MS && nowMs < window.end();
    }

    static synchronized boolean shouldSend(
            boolean enabled,
            boolean inUse,
            long screenOffSinceMs,
            long nowMs,
            boolean force
    ) {
        if (force || lastEnabled == null || lastEnabled != enabled) return true;
        if (!enabled) return false;
        if (lastInUse == null || lastInUse != inUse) return true;
        if (!inUse && screenOffSinceMs > 0L
                && nowMs - screenOffSinceMs >= SUPPRESS_AFTER_SEC * 1000L
                && confirmedOffSinceMs != screenOffSinceMs) {
            return true;
        }
        return nowMs - lastSentAtMs >= HEARTBEAT_MS;
    }

    static void reportIfNeeded(
            Context context,
            boolean enabled,
            boolean inUse,
            long screenOffSinceMs,
            int startMin,
            int endMin,
            boolean force
    ) {
        long nowMs = System.currentTimeMillis();
        if (!shouldSend(enabled, inUse, screenOffSinceMs, nowMs, force)) return;
        enqueueLatest(context.getApplicationContext(), enabled, inUse, inUse ? 0L : screenOffSinceMs, startMin, endMin);
    }

    static void reportDisabled(Context context, int startMin, int endMin) {
        enqueueLatest(context.getApplicationContext(), false, true, 0L, startMin, endMin);
    }

    static SleepReportResult classifySleepResponse(JSONObject response) {
        if (response == null) return SleepReportResult.FAILED;
        var state = response.optJSONObject("state");
        if (state == null) return SleepReportResult.FAILED;
        if (!state.isNull("asleep_cycle") && !state.optString("asleep_cycle", "").trim().isEmpty()) {
            return SleepReportResult.SUCCESS;
        }
        return SleepReportResult.OUTSIDE_WINDOW;
    }

    static WakeReportResult classifyWakeResponse(JSONObject response) {
        if (response == null) return WakeReportResult.FAILED;
        var state = response.optJSONObject("state");
        if (state == null || !state.has("manual_sleep_cycle")) return WakeReportResult.FAILED;
        if (state.isNull("manual_sleep_cycle") || state.optString("manual_sleep_cycle", "").trim().isEmpty()) {
            return WakeReportResult.SUCCESS;
        }
        return WakeReportResult.FAILED;
    }

    static JSONObject buildManualSleepBody(int startMin, int endMin, long nowMs) throws Exception {
        long backdatedOffMs = nowMs - (SUPPRESS_AFTER_SEC + 15L) * 1000L;
        return new JSONObject()
                .put("enabled", true)
                .put("in_use", false)
                .put("manual_sleep", true)
                .put("manual_wake", false)
                .put("bedtime_start_min", startMin)
                .put("bedtime_end_min", endMin)
                .put("suppress_after_sec", SUPPRESS_AFTER_SEC)
                .put("screen_off_since", backdatedOffMs / 1000.0);
    }

    static JSONObject buildManualWakeBody(int startMin, int endMin) throws Exception {
        return new JSONObject()
                .put("enabled", true)
                .put("in_use", true)
                .put("manual_sleep", false)
                .put("manual_wake", true)
                .put("bedtime_start_min", startMin)
                .put("bedtime_end_min", endMin)
                .put("suppress_after_sec", SUPPRESS_AFTER_SEC)
                .put("screen_off_since", JSONObject.NULL);
    }

    /** 桌面微件 / 小爱捷径 / NFC 床头贴一键报入睡：显式标记 manual_sleep=true，并绑定提交时的配对代际（P2-08/P2-R07）。 */
    static void reportSleepNow(Context context, int startMin, int endMin, Consumer<SleepReportResult> onResult) {
        Context app = context.getApplicationContext();
        String expectedGen = ChatConnection.ensureLegacyPairingGen(app);
        Handler main = new Handler(Looper.getMainLooper());
        WORKER.execute(() -> {
            SleepReportResult outcome;
            try {
                var connection = expectedGen.isEmpty() ? null : ChatConnection.load(app);
                if (connection == null || !expectedGen.equals(ChatConnection.activePairingGen(app))) {
                    outcome = SleepReportResult.UNPAIRED;
                } else {
                    long nowMs = System.currentTimeMillis();
                    long backdatedOffMs = nowMs - (SUPPRESS_AFTER_SEC + 15L) * 1000L;
                    var body = buildManualSleepBody(startMin, endMin, nowMs);
                    JSONObject resp = connection.callWhileAuthorized(
                            "bedtime-presence", body, () -> expectedGen.equals(ChatConnection.activePairingGen(app)));
                    outcome = classifySleepResponse(resp);
                    if ((outcome == SleepReportResult.SUCCESS || outcome == SleepReportResult.OUTSIDE_WINDOW)
                            && expectedGen.equals(ChatConnection.activePairingGen(app))) {
                        long sentMs = System.currentTimeMillis();
                        synchronized (BedtimePresenceReporter.class) {
                            lastEnabled = true;
                            lastInUse = false;
                            lastSentAtMs = sentMs;
                            confirmedOffSinceMs = backdatedOffMs;
                        }
                        new FocusStore(app).setBedtimePresenceLastSync(sentMs);
                    }
                }
            } catch (Exception failure) {
                Log.w("BedtimePresence", "Manual sleep report failed: " + failure.getClass().getSimpleName());
                outcome = SleepReportResult.FAILED;
            }
            if (onResult != null && (outcome == SleepReportResult.UNPAIRED
                    || expectedGen.equals(ChatConnection.activePairingGen(app)))) {
                SleepReportResult finalOutcome = outcome;
                main.post(() -> onResult.accept(finalOutcome));
            }
        });
    }

    /** #33：显式报「我醒了」，绑定提交时的配对代际（P2-08/P2-R07），解除当晚 manual_sleep 静默并恢复 QQ 早睡提醒。 */
    static void reportManualWake(Context context, int startMin, int endMin, Consumer<WakeReportResult> onResult) {
        Context app = context.getApplicationContext();
        String expectedGen = ChatConnection.ensureLegacyPairingGen(app);
        Handler main = new Handler(Looper.getMainLooper());
        WORKER.execute(() -> {
            WakeReportResult outcome;
            try {
                var connection = expectedGen.isEmpty() ? null : ChatConnection.load(app);
                if (connection == null || !expectedGen.equals(ChatConnection.activePairingGen(app))) {
                    outcome = WakeReportResult.UNPAIRED;
                } else {
                    var body = buildManualWakeBody(startMin, endMin);
                    JSONObject resp = connection.callWhileAuthorized(
                            "bedtime-presence", body, () -> expectedGen.equals(ChatConnection.activePairingGen(app)));
                    outcome = classifyWakeResponse(resp);
                    if (outcome == WakeReportResult.SUCCESS && expectedGen.equals(ChatConnection.activePairingGen(app))) {
                        long sentMs = System.currentTimeMillis();
                        synchronized (BedtimePresenceReporter.class) {
                            lastEnabled = true;
                            lastInUse = true;
                            lastSentAtMs = sentMs;
                            confirmedOffSinceMs = 0L;
                        }
                        new FocusStore(app).setBedtimePresenceLastSync(sentMs);
                    }
                }
            } catch (Exception failure) {
                Log.w("BedtimePresence", "Manual wake report failed: " + failure.getClass().getSimpleName());
                outcome = WakeReportResult.FAILED;
            }
            if (onResult != null && (outcome == WakeReportResult.UNPAIRED
                    || expectedGen.equals(ChatConnection.activePairingGen(app)))) {
                WakeReportResult finalOutcome = outcome;
                main.post(() -> onResult.accept(finalOutcome));
            }
        });
    }

    private static void enqueueLatest(
            Context app,
            boolean enabled,
            boolean inUse,
            long screenOffSinceMs,
            int startMin,
            int endMin
    ) {
        boolean startDrain = false;
        synchronized (BedtimePresenceReporter.class) {
            pendingReport = new PendingReport(app, enabled, inUse, screenOffSinceMs, startMin, endMin);
            acquireDrainWakeLockLocked(app);
            if (!draining) {
                draining = true;
                startDrain = true;
            }
        }
        if (startDrain) {
            WORKER.execute(BedtimePresenceReporter::drainLatest);
        }
    }

    private static void acquireDrainWakeLockLocked(Context app) {
        if (app == null) return;
        try {
            if (drainWakeLock == null) {
                PowerManager pm = app.getSystemService(PowerManager.class);
                if (pm == null) return;
                drainWakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "botheart:bedtime_presence");
                drainWakeLock.setReferenceCounted(false);
            }
            drainWakeLock.acquire(15_000L);
        } catch (RuntimeException ignored) {
            // 单元测试或受限环境下忽略 WakeLock 获取失败，不阻断上报
        }
    }

    private static void releaseDrainWakeLockLocked() {
        if (drainWakeLock == null) return;
        try {
            if (drainWakeLock.isHeld()) drainWakeLock.release();
        } catch (RuntimeException ignored) {
        }
    }

    private static void drainLatest() {
        try {
            while (true) {
                PendingReport next;
                synchronized (BedtimePresenceReporter.class) {
                    next = pendingReport;
                    pendingReport = null;
                    if (next == null) {
                        draining = false;
                        releaseDrainWakeLockLocked();
                        return;
                    }
                }
                sendNow(next.app, next.enabled, next.inUse, next.screenOffSinceMs, next.startMin, next.endMin);
            }
        } finally {
            synchronized (BedtimePresenceReporter.class) {
                if (pendingReport == null) {
                    draining = false;
                    releaseDrainWakeLockLocked();
                }
            }
        }
    }

    private static void sendNow(
            Context app,
            boolean enabled,
            boolean inUse,
            long screenOffSinceMs,
            int startMin,
            int endMin
    ) {
        try {
            var connection = ChatConnection.load(app);
            if (connection == null) return;
            var body = new JSONObject()
                    .put("enabled", enabled)
                    .put("in_use", inUse)
                    .put("bedtime_start_min", startMin)
                    .put("bedtime_end_min", endMin)
                    .put("suppress_after_sec", SUPPRESS_AFTER_SEC);
            if (!inUse && screenOffSinceMs > 0L) {
                body.put("screen_off_since", screenOffSinceMs / 1000.0);
            } else {
                body.put("screen_off_since", JSONObject.NULL);
            }
            connection.call("POST", "bedtime-presence", body);
            long sentMs = System.currentTimeMillis();
            synchronized (BedtimePresenceReporter.class) {
                lastEnabled = enabled;
                lastInUse = inUse;
                lastSentAtMs = sentMs;
                if (!inUse && screenOffSinceMs > 0L && sentMs - screenOffSinceMs >= SUPPRESS_AFTER_SEC * 1000L) {
                    confirmedOffSinceMs = screenOffSinceMs;
                } else if (inUse) {
                    confirmedOffSinceMs = 0L;
                }
            }
            new FocusStore(app).setBedtimePresenceLastSync(sentMs);
        } catch (Exception failure) {
            Log.w("BedtimePresence", "Bedtime presence report skipped: " + failure.getClass().getSimpleName());
        }
    }

    static synchronized void clear() {
        lastEnabled = null;
        lastInUse = null;
        lastSentAtMs = 0L;
        confirmedOffSinceMs = 0L;
        pendingReport = null;
    }

    static void clear(Context context) {
        clear();
        if (context != null) {
            new FocusStore(context.getApplicationContext()).setBedtimePresenceLastSync(0L);
        }
    }

    static synchronized void resetForTest() {
        clear();
    }
}
