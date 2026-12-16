package org.botheart.companion;

import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.content.ComponentName;
import android.content.Context;
import android.util.Log;
import java.io.IOException;
import java.time.LocalDate;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.JSONObject;

final class UsageReportRequests {
    static final int JOB = 744;
    private static final String AUTHORIZATION = "requests.authorization";
    private static final String ROUTE = "usage-report-requests";
    private static final String ENABLE = "enable";
    private static final String ACTIVE = "active";
    private static final String DISABLE = "disable";
    private static final AtomicBoolean polling = new AtomicBoolean();

    private UsageReportRequests() {}

    private static String authorization(Context context, ChatConnection connection) {
        if (connection == null) return "";
        String prefix = UsageReportJob.pairing(connection) + ":";
        String value = stored(context);
        return value.startsWith(prefix) ? value.substring(prefix.length()) : "";
    }

    private static String stored(Context context) {
        return UsageReportJob.prefs(context).getString(AUTHORIZATION, "");
    }

    static boolean enabled(Context context, ChatConnection connection) {
        String state = authorization(context, connection);
        return state.startsWith(ACTIVE) || state.startsWith(ENABLE);
    }

    static boolean pending(Context context, ChatConnection connection) {
        String state = authorization(context, connection);
        return state.startsWith(ENABLE) || state.startsWith(DISABLE);
    }

    static synchronized void setEnabled(Context context, ChatConnection connection, boolean enabled) {
        UsageReportJob.prefs(context).edit().putString(AUTHORIZATION,
                UsageReportJob.pairing(connection) + ":" + (enabled ? ENABLE : DISABLE) + ":" + UUID.randomUUID()).apply();
        restore(context);
    }

    static synchronized void clear(Context context) {
        UsageReportJob.prefs(context).edit().remove(AUTHORIZATION).apply();
        restore(context);
    }

    static synchronized void pairingSaved(Context context, ChatConnection connection) {
        if (!stored(context).isEmpty() && authorization(context, connection).isEmpty()) clear(context);
    }

    static synchronized void restore(Context context) {
        var scheduler = context.getSystemService(JobScheduler.class);
        if (stored(context).isEmpty()) {
            scheduler.cancel(JOB);
        } else if (scheduler.getPendingJob(JOB) == null) {
            scheduler.schedule(new JobInfo.Builder(JOB, new ComponentName(context, UsageReportJob.class))
                    .setPeriodic(15 * 60_000L).setPersisted(true)
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).build());
        }
    }

    static void poll(Context context) {
        if (stored(context).isEmpty() || !polling.compareAndSet(false, true)) return;
        try {
            var connection = ChatConnection.load(context);
            String state = authorization(context, connection);
            if (state.isEmpty() || Thread.currentThread().isInterrupted()) return;
            if (!state.startsWith(ACTIVE)) {
                boolean desired = state.startsWith(ENABLE);
                var response = connection.call("POST", ROUTE, new JSONObject().put("enabled", desired));
                if (response.getBoolean("enabled") != desired) throw new IOException("Unexpected authorization response");
                if (!acknowledge(context, connection, state, desired) || !desired) return;
                state = ACTIVE + state.substring(ENABLE.length());
            }
            if (!canRespond(context, connection, state)) return;
            var response = connection.call("GET", ROUTE, null);
            if (!response.getBoolean("enabled")) {
                acknowledge(context, connection, state, false);
                return;
            }
            var requests = response.getJSONArray("requests");
            int limit = Math.min(requests.length(), 20);
            for (int i = 0; i < limit; i++) {
                if (!canRespond(context, connection, state)) return;
                try {
                    var request = requests.getJSONObject(i);
                    String id = request.getString("id");
                    var start = LocalDate.parse(request.getString("start"));
                    var end = LocalDate.parse(request.getString("end"));
                    if (id.isEmpty() || !UsageReport.validCustomRange(start, end, LocalDate.now())) continue;
                    var report = UsageReportJob.custom(context, start, end);
                    deliver(context, connection, report, id, state);
                } catch (Exception itemFailure) {
                    Log.w("UsageReportRequests", "Skipped malformed or failed QQ report request: " + itemFailure.getClass().getSimpleName());
                }
            }
        } catch (Exception failure) {
            Log.w("UsageReportRequests", "QQ report request sync failed: " + failure.getClass().getSimpleName());
        } finally {
            polling.set(false);
        }
    }

    private static synchronized boolean acknowledge(Context context, ChatConnection connection, String expected,
            boolean enabled) {
        if (!expected.equals(authorization(context, connection))) return false;
        if (!enabled) {
            clear(context);
        } else {
            UsageReportJob.prefs(context).edit().putString(AUTHORIZATION,
                    UsageReportJob.pairing(connection) + ":" + ACTIVE + expected.substring(ENABLE.length())).apply();
        }
        return true;
    }

    private static boolean canRespond(Context context, ChatConnection connection, String state) {
        return !Thread.currentThread().isInterrupted() && state.startsWith(ACTIVE)
                && state.equals(authorization(context, connection)) && new AndroidUsage(context).allowed();
    }

    static String send(Context context, ChatConnection connection, JSONObject report) throws Exception {
        return deliver(context, connection, report, null, "");
    }

    private static String deliver(Context context, ChatConnection connection, JSONObject report, String requestId,
            String state) throws Exception {
        String binding = UsageReportJob.pairing(connection);
        var paired = ChatConnection.load(context);
        var body = payload(report, requestId);
        if (paired == null || !binding.equals(UsageReportJob.pairing(paired))
                || (requestId != null && !canRespond(context, connection, state))) {
            throw new IOException("Pairing or authorization changed");
        }
        var response = requestId == null ? connection.call("POST", "usage-reports", body)
                : connection.callWhileAuthorized("usage-reports", body, () -> canRespond(context, connection, state));
        String status = response.getString("status");
        return switch (status) {
            case "sent", "uncertain" -> status;
            default -> throw new IOException("Unknown report delivery status");
        };
    }

    static JSONObject payload(JSONObject report, String requestId) throws org.json.JSONException {
        var body = new JSONObject().put("kind", "custom").put("start", report.getString("start"))
                .put("end", report.getString("end")).put("summary", UsageReportJob.message(report));
        if (requestId != null) body.put("request_id", requestId);
        return body;
    }
}
