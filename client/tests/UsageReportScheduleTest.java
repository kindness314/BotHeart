package org.botheart.companion;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.time.LocalDate;
import java.time.ZonedDateTime;
import org.junit.Test;

public class UsageReportScheduleTest {
    @Test public void mondayBeforeScheduleKeepsPreviousCompletedWeek() {
        var early = ZonedDateTime.parse("2026-12-07T07:59:00+08:00[Asia/Shanghai]");
        assertEquals(LocalDate.parse("2026-11-29"), UsageReportSchedule.latestEnd(early, 480, true));
        assertEquals(LocalDate.parse("2026-12-06"), UsageReportSchedule.latestEnd(early.plusMinutes(1), 480, true));
    }

    @Test public void dailyUsesLocalCalendarAndConfiguredTime() {
        var now = ZonedDateTime.parse("2026-12-08T22:29:00+08:00[Asia/Shanghai]");
        assertEquals(LocalDate.parse("2026-12-06"), UsageReportSchedule.latestEnd(now, 1350, false));
        assertEquals(LocalDate.parse("2026-12-07"), UsageReportSchedule.latestEnd(now.plusMinutes(1), 1350, false));
    }

    @Test public void catchUpKeepsOnlyYesterdaysPushWindow() {
        var before = ZonedDateTime.parse("2026-12-09T07:59:00+08:00[Asia/Shanghai]");
        var yesterday = LocalDate.parse("2026-12-08");
        assertTrue(UsageReportSchedule.dailyExpired(yesterday.minusDays(1), before));
        assertFalse(UsageReportSchedule.dailyDue(yesterday.minusDays(1), before, 480));
        assertFalse(UsageReportSchedule.dailyDue(yesterday, before, 480));
        assertTrue(UsageReportSchedule.dailyDue(yesterday, before.plusMinutes(1), 480));
        assertTrue(UsageReportSchedule.dailyExpired(yesterday, before.plusDays(1)));
    }

    @Test public void mondayAfterDstUsesPreviousCalendarWeek() {
        var monday = ZonedDateTime.parse("2026-11-02T08:00:00-05:00[America/New_York]");
        var sunday = UsageReportSchedule.latestEnd(monday, 480, true);
        assertEquals(LocalDate.parse("2026-11-01"), sunday);
        assertEquals(LocalDate.parse("2026-10-26"), UsageReportSchedule.start(sunday, true));
    }
}
