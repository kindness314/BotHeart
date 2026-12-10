package org.botheart.companion;

import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.time.temporal.ChronoUnit;
import java.time.zone.ZoneOffsetTransition;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.function.Function;

final class UsageReport {
    record AppInfo(String label, String category) {}

    static final class AppUsage {
        AppInfo info;
        long millis;

        AppUsage(AppInfo info, long millis) {
            this.info = info;
            this.millis = millis;
        }
    }

    final LocalDate start;
    final long[] days;
    final boolean[] completeDays;
    final boolean[] observedDays;
    final long[] hours = new long[24];
    final Map<String, AppUsage> apps = new HashMap<>();
    long totalMillis;
    long bedtimeMillis;
    boolean complete;
    boolean legacySystemTime;

    UsageReport(LocalDate start, int days) {
        this.start = start;
        this.days = new long[days];
        this.completeDays = new boolean[days];
        this.observedDays = new boolean[days];
    }

    static UsageReport measure(List<FocusRule.Event> events, LocalDate start, LocalDate endExclusive,
            ZoneId zone, long observedUntil, int bedtimeStart, int bedtimeEnd, Function<String, AppInfo> appInfo) {
        UsageReport report = new UsageReport(start, dayCount(start, endExclusive));
        long firstEvent = events.isEmpty() ? Long.MAX_VALUE : events.get(0).at();
        for (int day = 0; day < report.days.length; day++) {
            LocalDate date = start.plusDays(day);
            report.observedDays[day] = firstEvent < Math.min(observedUntil, endBoundary(date.plusDays(1), zone));
            report.completeDays[day] = firstEvent <= midnight(date, zone)
                    && observedUntil >= endBoundary(date.plusDays(1), zone);
        }
        long cursor = midnight(start, zone);
        long end = endBoundary(endExclusive, zone);
        long until = Math.min(observedUntil, end);
        report.complete = firstEvent <= cursor && observedUntil >= end;
        if (until <= cursor) return report;

        Foreground foreground = new Foreground(events, until);
        for (FocusRule.Event event : events) {
            if (event.at() >= until) break;
            if (cursor < event.at()) {
                if (foreground.active()) {
                    report.add(cursor, event.at(), foreground.packageName(), zone, bedtimeStart, bedtimeEnd, appInfo);
                }
                cursor = event.at();
            }
            foreground.apply(event);
        }
        if (cursor < until && foreground.active()) {
            report.add(cursor, until, foreground.packageName(), zone, bedtimeStart, bedtimeEnd, appInfo);
        }
        return report;
    }

    private void add(long from, long until, String packageName, ZoneId zone, int bedtimeStart, int bedtimeEnd,
            Function<String, AppInfo> appInfo) {
        if (UsageReportCategories.isSystemService(packageName)) return;
        long counted = 0;
        for (long cursor = from; cursor < until;) {
            Instant instant = Instant.ofEpochMilli(cursor);
            var local = instant.atZone(zone);
            long nextHour = local.toLocalDateTime().truncatedTo(ChronoUnit.HOURS).plusHours(1)
                    .toInstant(local.getOffset()).toEpochMilli();
            // Some zones change by 30 minutes or change offset away from the top of the hour.
            ZoneOffsetTransition transition = zone.getRules().nextTransition(instant);
            long boundary = Math.min(until, nextHour);
            if (transition != null) boundary = Math.min(boundary, transition.getInstant().toEpochMilli());
            long day = ChronoUnit.DAYS.between(start, local.toLocalDate());
            if (day >= 0 && day < days.length) {
                long elapsed = boundary - cursor;
                days[(int) day] += elapsed;
                hours[local.getHour()] += elapsed;
                counted += elapsed;
                bedtimeMillis += bedtimeOverlap(cursor, boundary, zone, bedtimeStart, bedtimeEnd);
            }
            cursor = boundary;
        }
        if (counted == 0) return;
        totalMillis += counted;
        apps.computeIfAbsent(packageName, name -> new AppUsage(appInfo.apply(name), 0)).millis += counted;
    }

    private static long bedtimeOverlap(long from, long until, ZoneId zone, int startMinute, int endMinute) {
        long total = 0;
        while (from < until) {
            BedtimeWindow window = BedtimeWindow.at(from, zone, startMinute, endMinute);
            if (window.start() >= until) break;
            long end = Math.min(until, window.end());
            total += Math.max(0, end - Math.max(from, window.start()));
            from = end;
        }
        return total;
    }

    static UsageReport week(LocalDate start, List<UsageReport> snapshots) {
        return combineDays(start, 7, snapshots);
    }

    static boolean validCustomRange(LocalDate start, LocalDate end, LocalDate today) {
        return start.getYear() >= 1 && start.getYear() <= 9999 && end.getYear() <= 9999
                && !end.isBefore(start) && !end.isAfter(today) && ChronoUnit.DAYS.between(start, end) < 56;
    }

    static UsageReport combineDays(LocalDate start, int count, List<UsageReport> snapshots) {
        UsageReport report = new UsageReport(start, count);
        UsageReport[] byDate = new UsageReport[count];
        for (UsageReport snapshot : snapshots) {
            long index = ChronoUnit.DAYS.between(start, snapshot.start);
            if (index < 0 || index >= byDate.length) continue;
            UsageReport existing = byDate[(int) index];
            if (existing == null || (!existing.complete && snapshot.complete)) byDate[(int) index] = snapshot;
        }
        report.complete = true;
        for (int day = 0; day < byDate.length; day++) {
            UsageReport snapshot = byDate[day];
            if (snapshot == null) {
                report.complete = false;
                continue;
            }
            report.observedDays[day] = snapshot.complete || snapshot.observedDays[0];
            report.completeDays[day] = snapshot.complete;
            report.complete &= snapshot.complete;
            report.legacySystemTime |= snapshot.legacySystemTime;
            report.days[day] = snapshot.totalMillis;
            report.totalMillis += snapshot.totalMillis;
            report.bedtimeMillis += snapshot.bedtimeMillis;
            for (int h = 0; h < report.hours.length; h++) report.hours[h] += snapshot.hours[h];
            snapshot.apps.forEach((name, usage) -> {
                AppUsage combined = report.apps.computeIfAbsent(name, key -> new AppUsage(usage.info, 0));
                combined.millis += usage.millis;
                combined.info = usage.info;
            });
        }
        return report;
    }

    static int dayCount(LocalDate start, LocalDate endExclusive) {
        if (!start.isBefore(endExclusive)) throw new IllegalArgumentException("Usage report dates must increase");
        return Math.toIntExact(ChronoUnit.DAYS.between(start, endExclusive));
    }

    static long midnight(LocalDate date, ZoneId zone) {
        return date.atStartOfDay(zone).toInstant().toEpochMilli();
    }

    static long endBoundary(LocalDate nextDate, ZoneId zone) {
        var midnight = nextDate.atStartOfDay();
        ZoneOffsetTransition transition = zone.getRules().getTransition(midnight);
        if (transition != null && transition.isOverlap()
                && transition.getDateTimeAfter().toLocalDate().isBefore(nextDate)) {
            // The previous date resumes after the first midnight, so use the second boundary.
            return midnight.toInstant(transition.getOffsetAfter()).toEpochMilli();
        }
        return midnight(nextDate, zone);
    }

    static AppInfo appInfo(String packageName, String label, String category, Map<String, String> overrides) {
        String override = overrides.get(packageName);
        return new AppInfo(label == null || label.isBlank() ? packageName : label,
                override == null || override.isBlank() ? category : override.strip());
    }

    static int minutes(long millis) { return Math.toIntExact(millis / 60_000L); }

    Integer deltaMinutes(UsageReport previousWeek) {
        if (!complete || previousWeek == null || !previousWeek.complete) return null;
        return minutes(totalMillis) - minutes(previousWeek.totalMillis);
    }

    String summary(UsageReport previousWeek) {
        String period = days.length == 7 ? "周报" : days.length == 1 ? "日报" : "报告";
        String text = "用机" + period + " · " + start + "：" + minutes(totalMillis) + " 分钟，睡前 "
                + minutes(bedtimeMillis) + " 分钟";
        if (!complete) text += "（记录不全）";
        if (previousWeek == null) return text;
        Integer delta = deltaMinutes(previousWeek);
        if (delta == null) return text + "。资料不全，无法比较上周";
        if (delta == 0) return text + "。与上周持平";
        return text + "。较上周" + (delta > 0 ? "增加 " : "减少 ") + Math.abs(delta) + " 分钟";
    }

    List<String> recommendations(UsageReport previousWeek) {
        List<String> advice = new ArrayList<>(3);
        int total = minutes(totalMillis);
        if (!complete) advice.add("系统记录覆盖不全，建议有连续日报后再评估变化。");
        if (total == 0) {
            if (complete) advice.add("本期用机不足 1 分钟，可以保留目前的用机安排。");
            advice.add("可用下一期同长度的记录复查用机时间，再决定是否设置限额。");
            return advice;
        }
        int peak = 0;
        for (int h = 1; h < hours.length; h++) if (hours[h] > hours[peak]) peak = h;
        if (hours[peak] > 0) {
            String peakTime = String.format(Locale.ROOT, "%02d:00–%02d:00", peak, peak + 1);
            int peakMinutes = minutes(hours[peak]);
            String duration = peakMinutes == 0 ? "不足 1 分钟" : peakMinutes + " 分钟";
            advice.add(peakTime + " 用机最集中（" + duration + "），可在该时段留一段免打扰时间。");
        } else {
            advice.add("本期累计用机 " + total + " 分钟，可在下一期查看分时记录，再选择需要限时的时段。");
        }
        int bedtime = minutes(bedtimeMillis);
        advice.add(bedtime > 0 ? "睡前窗口累计用机 " + bedtime + " 分钟，可试着提前放下手机。"
                : "已记录的睡前用机不足 1 分钟，可继续观察这个时段。");
        Integer delta = deltaMinutes(previousWeek);
        if (delta != null && delta > 0) advice.add("本周增加 " + delta + " 分钟，可用上周用机时长作为下周目标。");
        return advice;
    }

    private static final class Foreground {
        private record Activity(String packageName, String className) {}

        // Android's public events identify activity classes. Keep each resume to handle same-class windows.
        private final List<Activity> resumed = new ArrayList<>();
        private final Map<Activity, Integer> paused = new HashMap<>();
        private boolean interactive = true;
        private boolean locked;

        Foreground(List<FocusRule.Event> events, long until) {
            boolean knowScreen = false;
            boolean knowLock = false;
            for (FocusRule.Event event : events) {
                if (event.at() >= until || event.kind() == FocusRule.Kind.RESET || (knowScreen && knowLock)) break;
                switch (event.kind()) {
                    case SCREEN_ON, SCREEN_OFF -> {
                        if (!knowScreen) interactive = event.kind() == FocusRule.Kind.SCREEN_OFF;
                        knowScreen = true;
                    }
                    case LOCK, UNLOCK -> {
                        if (!knowLock) locked = event.kind() == FocusRule.Kind.UNLOCK;
                        knowLock = true;
                    }
                    default -> { }
                }
            }
        }

        boolean active() { return interactive && !locked && !resumed.isEmpty(); }

        String packageName() { return resumed.get(resumed.size() - 1).packageName(); }

        void apply(FocusRule.Event event) {
            switch (event.kind()) {
                case SCREEN_ON -> interactive = true;
                case SCREEN_OFF -> interactive = false;
                case LOCK -> locked = true;
                case UNLOCK -> locked = false;
                case RESET -> {
                    resumed.clear();
                    paused.clear();
                    interactive = false;
                    locked = false;
                }
                case RESUME, PAUSE, STOP -> activityChanged(event);
            }
        }

        private void activityChanged(FocusRule.Event event) {
            Activity activity = new Activity(event.app(), event.activity());
            int pausedCount = paused.getOrDefault(activity, 0);
            switch (event.kind()) {
                case RESUME -> {
                    removePaused(activity, pausedCount);
                    resumed.add(activity);
                }
                case PAUSE -> {
                    if (removeResumed(activity)) paused.put(activity, pausedCount + 1);
                }
                case STOP -> {
                    if (pausedCount > 0) removePaused(activity, pausedCount);
                    else removeResumed(activity);
                }
                default -> throw new IllegalArgumentException("Expected an activity event");
            }
        }

        private boolean removeResumed(Activity activity) {
            int index = resumed.lastIndexOf(activity);
            if (index < 0) return false;
            resumed.remove(index);
            return true;
        }

        private void removePaused(Activity activity, int count) {
            if (count == 1) paused.remove(activity);
            if (count > 1) paused.put(activity, count - 1);
        }
    }
}
