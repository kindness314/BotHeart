package org.botheart.companion;

import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import java.time.LocalDate;
import java.time.ZoneId;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Function;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

final class UsageReportCollector {
    private UsageReportCollector() {}

    static JSONObject collect(Context context, LocalDate start, LocalDate endExclusive, ZoneId zone,
            Map<String, String> categories) throws JSONException {
        boolean weekly = UsageReport.dayCount(start, endExclusive) == 7;
        LocalDate previousStart = weekly ? start.minusWeeks(1) : start;
        long now = System.currentTimeMillis();
        // The preceding calendar day supplies activity and screen state at midnight when it is retained.
        long from = UsageReport.midnight(previousStart.minusDays(1), zone);
        long until = Math.min(now, UsageReport.endBoundary(endExclusive, zone));
        List<FocusRule.Event> events = readEvents(context, from, until);
        FocusStore focus = new FocusStore(context);
        int bedtimeStart = focus.bedtimeStart();
        int bedtimeEnd = focus.bedtimeEnd();
        PackageManager packages = context.getPackageManager();
        Function<String, UsageReport.AppInfo> appInfo = name -> appInfo(packages, name, categories);
        UsageReport report = UsageReport.measure(events, start, endExclusive, zone, now, bedtimeStart, bedtimeEnd, appInfo);
        UsageReport previous = weekly
                ? UsageReport.measure(events, previousStart, start, zone, now, bedtimeStart, bedtimeEnd, appInfo)
                : null;
        return json(report, previous).put("zone", zone.getId());
    }

    static JSONObject aggregateWeek(LocalDate start, List<JSONObject> currentDays, List<JSONObject> previousDays)
            throws JSONException {
        UsageReport current = UsageReport.week(start, readSnapshots(currentDays));
        UsageReport previous = UsageReport.week(start.minusWeeks(1), readSnapshots(previousDays));
        return json(current, previous);
    }

    static JSONObject collectCustom(Context context, LocalDate start, LocalDate end, java.time.ZonedDateTime now,
            List<JSONObject> snapshots, Map<String, String> categories) throws JSONException {
        LocalDate today = now.toLocalDate();
        if (!UsageReport.validCustomRange(start, end, today)) throw new IllegalArgumentException("Invalid report dates");
        var zone = now.getZone();
        var byDate = new HashMap<LocalDate, UsageReport>();
        for (var snapshot : readSnapshots(snapshots)) {
            if (snapshot.start.isBefore(today)) byDate.put(snapshot.start, snapshot);
        }
        LocalDate firstGap = start;
        while (!firstGap.isAfter(end) && byDate.containsKey(firstGap) && byDate.get(firstGap).complete) {
            firstGap = firstGap.plusDays(1);
        }
        if (!firstGap.isAfter(end)) {
            long observedUntil = now.toInstant().toEpochMilli();
            var events = readEvents(context, UsageReport.midnight(firstGap.minusDays(1), zone),
                    Math.min(observedUntil, UsageReport.endBoundary(end.plusDays(1), zone)));
            var focus = new FocusStore(context);
            int bedtimeStart = focus.bedtimeStart(), bedtimeEnd = focus.bedtimeEnd();
            var packages = context.getPackageManager();
            var catalog = new HashMap<String, UsageReport.AppInfo>();
            Function<String, UsageReport.AppInfo> metadata = name -> catalog.computeIfAbsent(name,
                    key -> appInfo(packages, key, categories));
            int from = 0, until = 0;
            for (LocalDate day = firstGap; !day.isAfter(end); day = day.plusDays(1)) {
                var saved = byDate.get(day);
                if (saved != null && saved.complete) continue;
                var next = day.plusDays(1);
                long lower = UsageReport.midnight(day.minusDays(1), zone);
                long upper = UsageReport.endBoundary(next, zone);
                while (from < events.size() && events.get(from).at() < lower) from++;
                until = Math.max(from, until);
                while (until < events.size() && events.get(until).at() < upper) until++;
                if (from == until) continue;
                var residual = UsageReport.measure(events.subList(from, until), day, next, zone, observedUntil,
                        bedtimeStart, bedtimeEnd, metadata);
                // Partial sources may overlap. Use one per day to prevent double counting.
                if (saved == null || residual.complete || !saved.observedDays[0] || residual.totalMillis > saved.totalMillis) {
                    byDate.put(day, residual);
                }
            }
        }
        var packages = context.getPackageManager();
        for (var snapshot : byDate.values()) {
            snapshot.apps.forEach((name, usage) -> usage.info = UsageReportCategories.resolve(
                    name, usage.info, installedAppInfo(packages, name, usage.info), categories));
        }
        return customJson(start, end, today, new ArrayList<>(byDate.values())).put("zone", zone.getId());
    }

    static JSONObject aggregateCustom(LocalDate start, LocalDate end, LocalDate today, List<JSONObject> snapshots)
            throws JSONException {
        return customJson(start, end, today, readSnapshots(snapshots));
    }

    private static JSONObject customJson(LocalDate start, LocalDate end, LocalDate today, List<UsageReport> snapshots)
            throws JSONException {
        if (!UsageReport.validCustomRange(start, end, today)) throw new IllegalArgumentException("Invalid report dates");
        var report = UsageReport.combineDays(start, UsageReport.dayCount(start, end.plusDays(1)), snapshots);
        int missing = 0, partial = 0;
        for (int i = 0; i < report.days.length; i++) {
            if (!report.observedDays[i]) missing++;
            else if (!report.completeDays[i]) partial++;
        }
        String summary = "自定义用机总结 · " + start + " 至 " + end + "：共 " + UsageReport.minutes(report.totalMillis)
                + " 分钟，睡前 " + UsageReport.minutes(report.bedtimeMillis) + " 分钟";
        if (missing > 0 || partial > 0) summary += "。" + missing + " 天缺失，" + partial + " 天记录不全";
        if (end.equals(today)) summary += "。今天仅统计已过去的时段";
        var result = json(report, null).put("start", start.toString()).put("end", end.toString()).put("summary", summary);
        if (end.equals(today)) result.getJSONArray("days").getJSONObject(report.days.length - 1).put("today", true);
        return result;
    }

    private static List<FocusRule.Event> readEvents(Context context, long from, long until) {
        if (until <= from) return List.of();
        AndroidUsage usage = new AndroidUsage(context);
        try {
            if (usage.allowed()) {
                List<FocusRule.Event> events = usage.read(from, until, true);
                if (events != null) return events;
            }
        } catch (SecurityException denied) {
            // Access can be revoked between permission check and query.
        }
        return List.of();
    }

    private static UsageReport.AppInfo appInfo(PackageManager packages, String packageName, Map<String, String> overrides) {
        var empty = new UsageReport.AppInfo(null, UsageReportCategories.OTHER);
        return UsageReportCategories.resolve(packageName, empty, installedAppInfo(packages, packageName, empty), overrides);
    }

    static UsageReport.AppInfo installedAppInfo(PackageManager packages, String name, UsageReport.AppInfo saved) {
        try {
            var info = packages.getApplicationInfo(name, PackageManager.ApplicationInfoFlags.of(0));
            return new UsageReport.AppInfo(packages.getApplicationLabel(info).toString(), categoryLabel(info.category));
        } catch (PackageManager.NameNotFoundException missing) {
            return saved;
        }
    }

    private static String categoryLabel(int category) {
        return switch (category) {
            case ApplicationInfo.CATEGORY_GAME -> UsageReportCategories.GAME;
            case ApplicationInfo.CATEGORY_AUDIO -> UsageReportCategories.MUSIC;
            case ApplicationInfo.CATEGORY_VIDEO -> UsageReportCategories.VIDEO;
            case ApplicationInfo.CATEGORY_IMAGE -> UsageReportCategories.PHOTO;
            case ApplicationInfo.CATEGORY_SOCIAL -> UsageReportCategories.COMMUNITY;
            case ApplicationInfo.CATEGORY_NEWS -> UsageReportCategories.READING;
            case ApplicationInfo.CATEGORY_MAPS -> UsageReportCategories.TRAVEL;
            case ApplicationInfo.CATEGORY_PRODUCTIVITY -> "效率工具";
            case ApplicationInfo.CATEGORY_ACCESSIBILITY -> "无障碍";
            default -> UsageReportCategories.OTHER;
        };
    }

    private static List<UsageReport> readSnapshots(List<JSONObject> snapshots) throws JSONException {
        List<UsageReport> reports = new ArrayList<>(snapshots.size());
        for (JSONObject snapshot : snapshots) {
            if (snapshot == null) continue;
            JSONArray days = snapshot.getJSONArray("days");
            if (days.length() != 1) throw new JSONException("Aggregation requires daily snapshots");
            LocalDate date = LocalDate.parse(days.getJSONObject(0).getString("date"));
            UsageReport report = new UsageReport(date, 1);
            report.complete = snapshot.getBoolean("complete");
            report.legacySystemTime = snapshot.optBoolean("legacy_system_time");
            report.totalMillis = duration(snapshot, "total_millis", "total_minutes");
            report.observedDays[0] = days.getJSONObject(0).optBoolean("observed", report.complete || report.totalMillis > 0);
            report.bedtimeMillis = duration(snapshot, "bedtime_millis", "bedtime_minutes");
            JSONArray hourMillis = snapshot.optJSONArray("hours_millis");
            JSONArray hours = snapshot.getJSONArray("hours");
            for (int h = 0; h < report.hours.length; h++) {
                report.hours[h] = hourMillis == null ? hours.getInt(h) * 60_000L : hourMillis.getLong(h);
            }
            JSONArray apps = snapshot.getJSONArray("apps");
            for (int i = 0; i < apps.length(); i++) {
                JSONObject app = apps.getJSONObject(i);
                long millis = duration(app, "millis", "minutes");
                if (millis <= 0) continue;
                String packageName = app.getString("package");
                if (UsageReportCategories.isSystemService(packageName)) {
                    report.legacySystemTime = true;
                    continue;
                }
                report.apps.put(packageName, new UsageReport.AppUsage(
                        new UsageReport.AppInfo(app.getString("label"), app.getString("category")), millis));
            }
            reports.add(report);
        }
        return reports;
    }

    private static long duration(JSONObject json, String millis, String minutes) throws JSONException {
        return json.has(millis) ? json.getLong(millis) : json.getInt(minutes) * 60_000L;
    }

    private static JSONObject json(UsageReport report, UsageReport previousWeek) throws JSONException {
        JSONArray apps = new JSONArray();
        Map<String, Long> categoryMillis = new HashMap<>();
        var orderedApps = new ArrayList<>(report.apps.entrySet());
        orderedApps.sort(Comparator.<Map.Entry<String, UsageReport.AppUsage>>comparingLong(entry -> entry.getValue().millis)
                .reversed().thenComparing(Map.Entry::getKey));
        for (var entry : orderedApps) {
            var app = entry.getValue();
            apps.put(new JSONObject().put("package", entry.getKey()).put("label", app.info.label())
                    .put("category", app.info.category()).put("minutes", UsageReport.minutes(app.millis))
                    .put("millis", app.millis));
            categoryMillis.merge(app.info.category(), app.millis, Long::sum);
        }
        JSONArray categories = UsageReportCategories.rows(categoryMillis);
        JSONArray days = new JSONArray();
        for (int i = 0; i < report.days.length; i++) {
            days.put(new JSONObject().put("date", report.start.plusDays(i).toString())
                    .put("minutes", UsageReport.minutes(report.days[i])).put("millis", report.days[i])
                    .put("complete", report.completeDays[i]).put("observed", report.observedDays[i]));
        }
        JSONArray hours = new JSONArray();
        JSONArray hourMillis = new JSONArray();
        for (long elapsed : report.hours) {
            hours.put(UsageReport.minutes(elapsed));
            hourMillis.put(elapsed);
        }
        JSONObject result = new JSONObject().put("total_minutes", UsageReport.minutes(report.totalMillis))
                .put("total_millis", report.totalMillis).put("complete", report.complete)
                .put("summary", report.summary(previousWeek)).put("recommendations", new JSONArray(report.recommendations(previousWeek)))
                .put("apps", apps).put("categories", categories).put("days", days).put("hours", hours)
                .put("hours_millis", hourMillis).put("bedtime_minutes", UsageReport.minutes(report.bedtimeMillis))
                .put("bedtime_millis", report.bedtimeMillis);
        if (report.legacySystemTime || (previousWeek != null && previousWeek.legacySystemTime)) {
            result.put("legacy_system_time", true);
        }
        if (previousWeek != null) {
            Integer delta = report.deltaMinutes(previousWeek);
            result.put("previous_week_complete", previousWeek.complete)
                    .put("previous_week_minutes", previousWeek.complete ? UsageReport.minutes(previousWeek.totalMillis) : JSONObject.NULL)
                    .put("week_delta_minutes", delta == null ? JSONObject.NULL : delta);
        }
        return result;
    }
}
