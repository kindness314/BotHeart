package org.botheart.companion;

import android.content.Context;
import android.util.Log;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONObject;

/**
 * 睡前 QQ 联动状态上报器：仅在睡前时段上报亮屏在用 / 持续息屏时间戳，不传任何应用明细。
 */
final class BedtimePresenceReporter {
    static final int SUPPRESS_AFTER_SEC = 600; // 10 分钟
    private static final long HEARTBEAT_MS = 10 * 60_000L;
    private static final long PRE_WINDOW_GRACE_MS = 15 * 60_000L;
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

    /** 桌面微件 / 小爱捷径 / NFC 床头贴一键报入睡：立刻上报已息屏超过静默阈值，停掉今夜后续固定催睡。 */
    static void reportSleepNow(Context context, int startMin, int endMin) {
        long nowMs = System.currentTimeMillis();
        long backdatedOffMs = nowMs - (SUPPRESS_AFTER_SEC + 15L) * 1000L;
        enqueueLatest(context.getApplicationContext(), true, false, backdatedOffMs, startMin, endMin);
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
            if (!draining) {
                draining = true;
                startDrain = true;
            }
        }
        if (startDrain) {
            WORKER.execute(BedtimePresenceReporter::drainLatest);
        }
    }

    private static void drainLatest() {
        while (true) {
            PendingReport next;
            synchronized (BedtimePresenceReporter.class) {
                next = pendingReport;
                pendingReport = null;
                if (next == null) {
                    draining = false;
                    return;
                }
            }
            sendNow(next.app, next.enabled, next.inUse, next.screenOffSinceMs, next.startMin, next.endMin);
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

    static synchronized void resetForTest() {
        clear();
    }
}
