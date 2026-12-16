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
import android.content.SharedPreferences;
import android.util.Log;
import java.io.InterruptedIOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.LocalDate;
import java.time.ZonedDateTime;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.TreeSet;
import java.util.UUID;
import org.json.JSONObject;

public final class UsageReportJob extends JobService {
    private static final int JOB = 741;
    private static final String CHANNEL = "usage_reports";
    private static final String GENERATION = "generation";
    private static final String REPORT = "report.";
    private static final String CATEGORY = "category.";
    private static final String PAIRING = "pairing";
    static final int DEFAULT_MINUTE = 8 * 60;
    private volatile Thread worker;
    private volatile Thread requestWorker;

    static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences(CHANNEL, MODE_PRIVATE);
    }

    static boolean enabled(Context context) {
        return prefs(context).contains(GENERATION);
    }

    static boolean notificationsAllowed(Context context) {
        var manager = context.getSystemService(NotificationManager.class);
        var channel = manager.getNotificationChannel(CHANNEL);
        return manager.areNotificationsEnabled() && (channel == null || channel.getImportance() != NotificationManager.IMPORTANCE_NONE);
    }

    static int minute(Context context, boolean weekly) {
        return prefs(context).getInt(kind(weekly) + ".minute", DEFAULT_MINUTE);
    }

    static void setMinute(Context context, boolean weekly, int minute) {
        prefs(context).edit().putInt(kind(weekly) + ".minute", minute).apply();
    }

    static boolean enable(Context context, ChatConnection connection) {
        if (connection == null || !new AndroidUsage(context).allowed() || !notificationsAllowed(context)) return false;
        var settings = prefs(context);
        var edit = settings.edit().putString(GENERATION, UUID.randomUUID().toString());
        String binding = pairing(connection);
        if (!binding.equals(settings.getString(PAIRING, ""))) {
            // Preserve local report history, but never transfer an old queue to a different pairing.
            for (String key : settings.getAll().keySet()) if (key.startsWith("qq.")) edit.remove(key);
        }
        edit.putString(PAIRING, binding);
        var now = ZonedDateTime.now();
        for (boolean weekly : new boolean[] {false, true}) {
            var latest = UsageReportSchedule.latestEnd(now, minute(context, weekly), weekly);
            edit.putString(kind(weekly) + ".cursor", latest.toString());
        }
        if (!edit.commit()) return false;
        if (restore(context)) return true;
        disable(context);
        return false;
    }

    static void disable(Context context) {
        prefs(context).edit().remove(GENERATION).apply();
        context.getSystemService(JobScheduler.class).cancel(JOB);
    }

    static boolean restore(Context context) {
        if (!enabled(context)) return false;
        var scheduler = context.getSystemService(JobScheduler.class);
        if (scheduler.getPendingJob(JOB) != null) return true;
        var component = new ComponentName(context, UsageReportJob.class);
        return scheduler.schedule(new JobInfo.Builder(JOB, component)
                .setPeriodic(15 * 60_000L).setPersisted(true).build()) == JobScheduler.RESULT_SUCCESS;
    }

    static void setCategory(Context context, String pkg, String category) {
        var edit = prefs(context).edit();
        if (category.isEmpty()) edit.remove(CATEGORY + pkg);
        else edit.putString(CATEGORY + pkg, category);
        edit.apply();
    }

    static java.util.List<String> dates(Context context, boolean weekly) {
        String prefix = REPORT + kind(weekly) + ".";
        return prefs(context).getAll().keySet().stream().filter(key -> key.startsWith(prefix))
                .map(key -> key.substring(prefix.length())).sorted(java.util.Comparator.reverseOrder()).toList();
    }

    static JSONObject report(Context context, boolean weekly, String date) {
        String raw = prefs(context).getString(REPORT + kind(weekly) + "." + date, null);
        if (raw == null) return null;
        try {
            return new JSONObject(raw);
        } catch (org.json.JSONException invalid) {
            Log.w("UsageReportJob", "Ignored corrupt stored usage report");
            return null;
        }
    }

    private static String kind(boolean weekly) { return weekly ? "weekly" : "daily"; }

    static String pairing(ChatConnection connection) {
        try {
            return java.util.Base64.getUrlEncoder().withoutPadding().encodeToString(MessageDigest.getInstance("SHA-256")
                    .digest((connection.origin() + "\n" + connection.token()).getBytes(StandardCharsets.UTF_8)));
        } catch (java.security.NoSuchAlgorithmException impossible) {
            throw new AssertionError(impossible);
        }
    }

    @Override public boolean onStartJob(JobParameters params) {
        if (params.getJobId() == UsageReportRequests.JOB) {
            requestWorker = new Thread(() -> {
                try {
                    UsageReportRequests.poll(this);
                } finally {
                    if (requestWorker == Thread.currentThread()) {
                        requestWorker = null;
                        jobFinished(params, false);
                    }
                }
            }, "usage-report-requests");
            requestWorker.start();
            return true;
        }
        var settings = prefs(this);
        String generation = settings.getString(GENERATION, "");
        if (generation.isEmpty()) return false;
        worker = new Thread(() -> {
            try {
                if (new AndroidUsage(this).allowed()) generate(settings, generation);
                postPendingNotices(settings, generation);
                drain(settings, generation);
            } catch (InterruptedIOException stopped) {
                Thread.currentThread().interrupt();
            } catch (Exception failure) {
                Log.w("UsageReportJob", "Usage report worker failed: " + failure.getClass().getSimpleName());
            } finally {
                if (worker == Thread.currentThread()) {
                    worker = null;
                    jobFinished(params, false);
                }
            }
        }, "usage-reports");
        worker.start();
        return true;
    }

    @Override public boolean onStopJob(JobParameters params) {
        if (params.getJobId() == UsageReportRequests.JOB) {
            var stopped = requestWorker;
            requestWorker = null;
            if (stopped != null) stopped.interrupt();
            return false;
        }
        var stopped = worker;
        worker = null;
        if (stopped != null) stopped.interrupt();
        return false;
    }

    private void checkRun(SharedPreferences settings, String generation) throws InterruptedIOException {
        if (Thread.currentThread().isInterrupted() || worker != Thread.currentThread()
                || !generation.equals(settings.getString(GENERATION, ""))) throw new InterruptedIOException();
    }

    private static HashMap<String, String> categories(SharedPreferences settings) {
        var overrides = new HashMap<String, String>();
        settings.getAll().forEach((key, value) -> {
            if (key.startsWith(CATEGORY) && value instanceof String category) {
                overrides.put(key.substring(CATEGORY.length()), category);
            }
        });
        return overrides;
    }

    static JSONObject displayCategories(Context context, JSONObject report) throws org.json.JSONException {
        var packages = context.getPackageManager();
        return UsageReportCategories.forDisplay(report, categories(prefs(context)),
                (name, archived) -> UsageReportCollector.installedAppInfo(packages, name, archived));
    }

    static JSONObject custom(Context context, LocalDate start, LocalDate end) throws Exception {
        var now = ZonedDateTime.now();
        if (!UsageReport.validCustomRange(start, end, now.toLocalDate())) throw new IllegalArgumentException("Invalid report dates");
        var snapshots = new ArrayList<JSONObject>();
        for (var date = start; !date.isAfter(end); date = date.plusDays(1)) {
            var snapshot = report(context, false, date.toString());
            if (snapshot != null) snapshots.add(snapshot);
        }
        return UsageReportCollector.collectCustom(context, start, end, now, snapshots, categories(prefs(context)));
    }

    private void generate(SharedPreferences settings, String generation) throws Exception {
        var now = ZonedDateTime.now();
        var overrides = categories(settings);
        for (boolean weekly : new boolean[] {false, true}) {
            String kind = kind(weekly);
            long step = weekly ? 7 : 1;
            var latest = UsageReportSchedule.latestEnd(now, minute(this, weekly), weekly);
            var cursor = LocalDate.parse(settings.getString(kind + ".cursor", latest.minusDays(step).toString()));
            // Android only keeps detailed recent events. Old gaps must not produce empty backfill notifications.
            var oldest = latest.minusDays(weekly ? 14 : 6);
            for (var end = cursor.plusDays(step); !end.isAfter(latest); end = end.plusDays(step)) {
                checkRun(settings, generation);
                if (end.isBefore(oldest)) { end = oldest; }
                var start = UsageReportSchedule.start(end, weekly);
                String id = kind + "." + end;
                if (!settings.contains(REPORT + id)) {
                    JSONObject report;
                    if (weekly) {
                        // Android's raw usage history can expire before the Monday report.
                        var current = days(settings, start, now, overrides, generation);
                        var previous = days(settings, start.minusWeeks(1), now, overrides, generation);
                        report = UsageReportCollector.aggregateWeek(start, current, previous);
                    } else {
                        report = UsageReportCollector.collect(this, start, end.plusDays(1), now.getZone(), overrides);
                    }
                    report.put("start", start.toString()).put("end", end.toString());
                    var update = settings.edit().putString(REPORT + id, report.toString())
                            .putString(kind + ".cursor", end.toString());
                    if (weekly || UsageReportSchedule.dailyDue(end, now, minute(this, false))) {
                        var payload = new JSONObject().put("kind", kind).put("start", start.toString())
                                .put("end", end.toString()).put("summary", message(report));
                        update.putString("qq." + id, payload.toString()).putBoolean("notice." + id, true);
                    }
                    checkRun(settings, generation);
                    if (!update.commit()) throw new java.io.IOException("Report storage failed");
                } else {
                    settings.edit().putString(kind + ".cursor", end.toString()).apply();
                }
            }
        }
        var retainFrom = now.toLocalDate().minusDays(56).toString();
        var cleanup = settings.edit();
        for (String key : settings.getAll().keySet()) {
            if (key.startsWith(REPORT) && key.substring(key.lastIndexOf('.') + 1).compareTo(retainFrom) < 0) {
                cleanup.remove(key);
            }
        }
        cleanup.apply();
    }

    private ArrayList<JSONObject> days(SharedPreferences settings, LocalDate start, ZonedDateTime now,
                                       HashMap<String, String> overrides, String generation) throws Exception {
        var days = new ArrayList<JSONObject>(7);
        for (int i = 0; i < 7; i++) {
            checkRun(settings, generation);
            var day = start.plusDays(i);
            String raw = settings.getString(REPORT + "daily." + day, null);
            days.add(raw != null ? new JSONObject(raw)
                    : UsageReportCollector.collect(this, day, day.plusDays(1), now.getZone(), overrides));
        }
        return days;
    }

    static String message(JSONObject report) {
        var text = new StringBuilder(report.optString("summary"));
        if (report.optBoolean("legacy_system_time")) text.append("。历史汇总包含当时记录的系统界面用量");
        var suggestions = report.optJSONArray("recommendations");
        if (suggestions != null) for (int i = 0; i < Math.min(3, suggestions.length()); i++) {
            text.append('\n').append(i + 1).append(". ").append(suggestions.optString(i));
        }
        if (text.length() <= 1200) return text.toString();
        int end = Character.isHighSurrogate(text.charAt(1199)) ? 1199 : 1200;
        return text.substring(0, end);
    }

    private void postPendingNotices(SharedPreferences settings, String generation) throws InterruptedIOException {
        var manager = getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "用机报告", NotificationManager.IMPORTANCE_DEFAULT));
        if (!notificationsAllowed(this)) return;
        for (String key : new TreeSet<>(settings.getAll().keySet())) {
            if (!key.startsWith("notice.")) continue;
            checkRun(settings, generation);
            boolean weekly = key.startsWith("notice.weekly.");
            String date = key.substring(key.lastIndexOf('.') + 1);
            if (!weekly && !dailyReady(settings, key, date)) continue;
            int id = weekly ? 743 : 742;
            var intent = new Intent(this, ComposeActivity.class).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP)
                    .setIdentifier(key).putExtra("usage_report_date", date)
                    .putExtra(ComposeActivity.SECTION_EXTRA, weekly ? "usage-weekly" : "usage-daily");
            var open = PendingIntent.getActivity(this, id, intent, PendingIntent.FLAG_IMMUTABLE);
            var notification = new Notification.Builder(this, CHANNEL).setSmallIcon(R.drawable.heartbeat)
                    .setContentTitle((weekly ? "用机周报 · 截至 " : "用机日报 · ") + date)
                    .setContentText("点击查看用量、时段和建议")
                    .setVisibility(Notification.VISIBILITY_PRIVATE).setContentIntent(open).setAutoCancel(true).setOnlyAlertOnce(true);
            try {
                manager.notify(key, id, notification.build());
            } catch (SecurityException revoked) {
                return;
            }
            settings.edit().remove(key).apply();
        }
    }

    private void drain(SharedPreferences settings, String generation) throws Exception {
        var connection = ChatConnection.load(this);
        if (connection == null || !pairing(connection).equals(settings.getString(PAIRING, ""))) return;
        for (String key : new TreeSet<>(settings.getAll().keySet())) {
            if (!key.startsWith("qq.")) continue;
            checkRun(settings, generation);
            var body = new JSONObject(settings.getString(key, ""));
            if ("daily".equals(body.getString("kind")) && !dailyReady(settings, key, body.getString("end"))) continue;
            var result = connection.call("POST", "usage-reports", body);
            checkRun(settings, generation);
            switch (result.optString("status")) {
                case "sent", "uncertain" -> settings.edit().remove(key)
                        .putString("delivery." + body.getString("kind"), result.getString("status")).apply();
                case "expired" -> settings.edit().remove(key).apply();
                default -> throw new java.io.IOException("Unknown report delivery status");
            }
        }
    }

    private boolean dailyReady(SharedPreferences settings, String key, String date) {
        var end = LocalDate.parse(date);
        var now = ZonedDateTime.now();
        if (UsageReportSchedule.dailyExpired(end, now)) {
            settings.edit().remove(key).apply();
            return false;
        }
        return UsageReportSchedule.dailyDue(end, now, minute(this, false));
    }
}
