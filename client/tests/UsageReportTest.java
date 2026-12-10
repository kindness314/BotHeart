package org.botheart.companion;

import static org.botheart.companion.FocusRule.Kind.*;
import static org.junit.Assert.*;

import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.util.List;
import java.util.Map;
import org.junit.Test;

public final class UsageReportTest {
    private static final ZoneId UTC = ZoneId.of("UTC");
    private static final LocalDate MONDAY = LocalDate.parse("2026-04-06");
    private static final String FIRST = "org.private.first";
    private static final String SECOND = "org.private.second";

    @Test public void splitScreenCountsOnlyTheMostRecentlyResumedApp() {
        UsageReport report = day(MONDAY, UTC, List.of(
                event("2026-04-05T23:55:00Z", SCREEN_ON, null, null),
                event("2026-04-06T08:00:00Z", RESUME, FIRST, "Editor"),
                event("2026-04-06T08:10:00Z", RESUME, FIRST, "Editor"),
                event("2026-04-06T08:15:00Z", RESUME, SECOND, "Viewer"),
                event("2026-04-06T08:20:00Z", PAUSE, FIRST, "Editor"),
                event("2026-04-06T08:25:00Z", STOP, FIRST, "Editor"),
                event("2026-04-06T08:35:00Z", STOP, SECOND, "Viewer"),
                event("2026-04-06T08:45:00Z", PAUSE, FIRST, "Editor")));

        assertTrue(report.complete);
        assertEquals(45 * 60_000L, report.totalMillis);
        assertEquals(25 * 60_000L, report.apps.get(FIRST).millis);
        assertEquals(20 * 60_000L, report.apps.get(SECOND).millis);
        assertEquals(45 * 60_000L, report.hours[8]);
    }

    @Test public void systemUiAndLauncherDoNotCountButSettingsStillDoes() {
        UsageReport report = day(MONDAY, UTC, List.of(
                event("2026-04-05T23:55:00Z", SCREEN_ON, null, null),
                event("2026-04-06T08:00:00Z", RESUME, "com.miui.home", "Launcher"),
                event("2026-04-06T08:05:00Z", PAUSE, "com.miui.home", "Launcher"),
                event("2026-04-06T08:05:00Z", RESUME, "com.android.systemui", "Panel"),
                event("2026-04-06T08:10:00Z", PAUSE, "com.android.systemui", "Panel"),
                event("2026-04-06T08:10:00Z", RESUME, "com.android.settings", "Settings"),
                event("2026-04-06T08:11:00Z", PAUSE, "com.android.settings", "Settings")));

        assertEquals(60_000L, report.totalMillis);
        assertEquals(60_000L, report.days[0]);
        assertEquals(60_000L, report.hours[8]);
        assertEquals(java.util.Set.of("com.android.settings"), report.apps.keySet());
    }

    @Test public void screenAndKeyguardIndependentlyExcludeForegroundTimeAndResetDiscardsOldApps() {
        UsageReport report = day(MONDAY, UTC, List.of(
                event("2026-04-05T23:50:00Z", SCREEN_ON, null, null),
                event("2026-04-05T23:55:00Z", RESUME, FIRST, "Editor"),
                event("2026-04-06T00:10:00Z", LOCK, null, null),
                event("2026-04-06T00:20:00Z", SCREEN_OFF, null, null),
                event("2026-04-06T00:30:00Z", UNLOCK, null, null),
                event("2026-04-06T00:40:00Z", SCREEN_ON, null, null),
                event("2026-04-06T01:00:00Z", RESET, null, null),
                event("2026-04-06T01:30:00Z", SCREEN_ON, null, null)));

        assertEquals(30 * 60_000L, report.totalMillis);
        assertEquals(30 * 60_000L, report.hours[0]);
        assertEquals(0, report.hours[1]);
        assertEquals(30 * 60_000L, report.bedtimeMillis);
    }

    @Test public void activeSessionCrossesMidnightAndBedtimeCutoff() {
        List<FocusRule.Event> events = List.of(
                event("2026-04-06T22:00:00Z", SCREEN_ON, null, null),
                event("2026-04-06T23:20:00Z", RESUME, FIRST, "Editor"),
                event("2026-04-07T00:20:00Z", PAUSE, FIRST, "Editor"));
        UsageReport report = measure(MONDAY, MONDAY.plusDays(2), UTC, "2026-04-08T00:00:00Z", events);

        assertEquals(60 * 60_000L, report.totalMillis);
        assertArrayEquals(new long[] {40 * 60_000L, 20 * 60_000L}, report.days);
        assertEquals(40 * 60_000L, report.hours[23]);
        assertEquals(20 * 60_000L, report.hours[0]);
        assertEquals(50 * 60_000L, report.bedtimeMillis);
        assertEquals(20 * 60_000L, day(MONDAY.plusDays(1), UTC, events).totalMillis);
    }

    @Test public void springForwardHourRemainsEmpty() {
        ZoneId zone = ZoneId.of("America/New_York");
        UsageReport report = day(LocalDate.parse("2026-03-08"), zone, List.of(
                event("2026-03-08T06:30:00Z", RESUME, FIRST, "Editor"),
                event("2026-03-08T07:30:00Z", PAUSE, FIRST, "Editor")));

        assertEquals(60 * 60_000L, report.totalMillis);
        assertEquals(30 * 60_000L, report.hours[1]);
        assertEquals(0, report.hours[2]);
        assertEquals(30 * 60_000L, report.hours[3]);
    }

    @Test public void fallBackAddsBothOccurrencesOfTheRepeatedHour() {
        ZoneId zone = ZoneId.of("America/New_York");
        UsageReport report = day(LocalDate.parse("2026-11-01"), zone, List.of(
                event("2026-11-01T04:30:00Z", RESUME, FIRST, "Editor"),
                event("2026-11-01T07:30:00Z", PAUSE, FIRST, "Editor")));

        assertEquals(180 * 60_000L, report.totalMillis);
        assertEquals(30 * 60_000L, report.hours[0]);
        assertEquals(120 * 60_000L, report.hours[1]);
        assertEquals(30 * 60_000L, report.hours[2]);
        assertEquals(180 * 60_000L, report.bedtimeMillis);
    }

    @Test public void halfHourClockChangeMovesOnlyElapsedTimeIntoTheNewHour() {
        ZoneId zone = ZoneId.of("Australia/Lord_Howe");
        UsageReport report = day(LocalDate.parse("2026-10-04"), zone, List.of(
                event("2026-10-03T15:15:00Z", RESUME, FIRST, "Editor"),
                event("2026-10-03T16:15:00Z", PAUSE, FIRST, "Editor")));

        assertEquals(60 * 60_000L, report.totalMillis);
        assertEquals(15 * 60_000L, report.hours[1]);
        assertEquals(30 * 60_000L, report.hours[2]);
        assertEquals(15 * 60_000L, report.hours[3]);
    }

    @Test public void midnightRollbackAttributesMinutesToTheActualLocalDate() {
        ZoneId zone = ZoneId.of("America/St_Johns");
        LocalDate saturday = LocalDate.parse("1987-10-24");
        List<FocusRule.Event> events = List.of(
                event("1987-10-24T02:00:00Z", SCREEN_ON, null, null),
                event("1987-10-25T02:20:00Z", RESUME, FIRST, "Editor"),
                event("1987-10-25T02:50:00Z", PAUSE, FIRST, "Editor"));

        UsageReport report = measure(saturday, saturday.plusDays(1), zone, "1987-10-25T03:30:00Z", events);
        assertEquals(29 * 60_000L, report.totalMillis);
        assertEquals(29 * 60_000L, report.hours[23]);
        assertEquals(0, report.hours[0]);
        assertTrue(report.complete);
        assertFalse(measure(saturday, saturday.plusDays(1), zone, "1987-10-25T02:45:00Z", events).complete);

        UsageReport sunday = day(saturday.plusDays(1), zone, events);
        assertEquals(60_000L, sunday.totalMillis);
        assertEquals(60_000L, sunday.hours[0]);
    }

    @Test public void coverageIsIncompleteWithoutHistoryAtStartOrBeforeTheDayEnds() {
        List<FocusRule.Event> events = List.of(event("2026-04-06T08:00:00Z", RESUME, FIRST, "Editor"));
        assertFalse(day(MONDAY, UTC, events).complete);
        assertFalse(day(MONDAY, UTC, List.of()).complete);
        assertTrue(day(MONDAY, UTC, List.of(event("2026-04-05T23:00:00Z", SCREEN_OFF, null, null))).complete);

        UsageReport unfinished = measure(MONDAY, MONDAY.plusDays(1), UTC, "2026-04-06T00:20:00Z", List.of(
                event("2026-04-05T23:55:00Z", RESUME, FIRST, "Editor"),
                event("2026-04-06T00:30:00Z", PAUSE, FIRST, "Editor")));
        assertFalse(unfinished.complete);
        assertEquals(20 * 60_000L, unfinished.totalMillis);
    }

    @Test public void snapshotWeekUsesDatedDaysAndKeepsFractionalMinutes() {
        UsageReport first = snapshot(MONDAY, true, 40_000L, "原分类");
        UsageReport next = snapshot(MONDAY.plusDays(1), true, 35_000L, "新分类");
        UsageReport week = UsageReport.week(MONDAY, List.of(next, first, snapshot(MONDAY, false, 60_000, "旧数据"),
                snapshot(MONDAY.minusDays(1), true, 90_000, "上一周")));

        assertFalse(week.complete);
        assertEquals(75_000, week.totalMillis);
        assertArrayEquals(new long[] {40_000, 35_000, 0, 0, 0, 0, 0}, week.days);
        assertEquals(75_000, week.bedtimeMillis);
        assertEquals(75_000, week.hours[0]);
        assertEquals(75_000, week.apps.get(FIRST).millis);
        assertEquals("新分类", week.apps.get(FIRST).info.category());
    }

    @Test public void weeklyComparisonNeedsBothFullWeeksAndUsesNoAppMetadataInCopy() {
        List<UsageReport> current = java.util.stream.IntStream.range(0, 7)
                .mapToObj(i -> snapshot(MONDAY.plusDays(i), true, 120_000L, "Private Category")).toList();
        List<UsageReport> previous = java.util.stream.IntStream.range(0, 7)
                .mapToObj(i -> snapshot(MONDAY.minusWeeks(1).plusDays(i), true, 60_000L, "Private Category")).toList();
        UsageReport week = UsageReport.week(MONDAY, current);
        UsageReport prior = UsageReport.week(MONDAY.minusWeeks(1), previous);

        assertTrue(week.complete);
        assertEquals(Integer.valueOf(7), week.deltaMinutes(prior));
        UsageReport partialPrior = UsageReport.week(MONDAY.minusWeeks(1), previous.subList(0, 6));
        assertNull(week.deltaMinutes(partialPrior));
        assertTrue(week.summary(partialPrior).contains("资料不全"));
        String text = week.summary(prior) + String.join(" ", week.recommendations(prior));
        assertFalse(text.contains(FIRST));
        assertFalse(text.contains("Private App"));
        assertFalse(text.contains("Private Category"));
        assertTrue(text.contains("7 分钟"));
        assertTrue(week.recommendations(prior).size() >= 2 && week.recommendations(prior).size() <= 3);
    }

    @Test public void sparseLegacyHoursDoNotInventAPeakTime() {
        UsageReport report = snapshot(MONDAY, true, 120_000, "Private Category");
        report.hours[0] = 0;
        var recommendations = report.recommendations(null);
        assertEquals(2, recommendations.size());
        assertFalse(String.join(" ", recommendations).contains("00:00"));
    }

    @Test public void categoryOverrideCanClassifyAnAppThatAndroidCannotResolve() {
        UsageReport.AppInfo app = UsageReport.appInfo(FIRST, null, "其他", Map.of(FIRST, "  学习  "));
        assertEquals(FIRST, app.label());
        assertEquals("学习", app.category());
        assertEquals("社交", UsageReport.appInfo(FIRST, "聊天", "社交", Map.of(FIRST, " ")).category());
    }

    private static UsageReport snapshot(LocalDate date, boolean complete, long millis, String category) {
        UsageReport result = new UsageReport(date, 1);
        result.complete = complete;
        result.totalMillis = result.days[0] = result.hours[0] = result.bedtimeMillis = millis;
        result.apps.put(FIRST, new UsageReport.AppUsage(new UsageReport.AppInfo("Private App", category), millis));
        return result;
    }

    private static UsageReport day(LocalDate date, ZoneId zone, List<FocusRule.Event> events) {
        return UsageReport.measure(events, date, date.plusDays(1), zone, date.plusDays(1).atStartOfDay(zone)
                .toInstant().toEpochMilli(), BedtimeWindow.DEFAULT_START, BedtimeWindow.DEFAULT_END,
                name -> new UsageReport.AppInfo("Private App", "Private Category"));
    }

    private static UsageReport measure(LocalDate start, LocalDate end, ZoneId zone, String now, List<FocusRule.Event> events) {
        return UsageReport.measure(events, start, end, zone, Instant.parse(now).toEpochMilli(),
                BedtimeWindow.DEFAULT_START, BedtimeWindow.DEFAULT_END,
                name -> new UsageReport.AppInfo("Private App", "Private Category"));
    }

    private static FocusRule.Event event(String at, FocusRule.Kind kind, String app, String activity) {
        return new FocusRule.Event(Instant.parse(at).toEpochMilli(), kind, app, activity);
    }
}
