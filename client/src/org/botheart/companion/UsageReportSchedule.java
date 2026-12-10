package org.botheart.companion;

import java.time.DayOfWeek;
import java.time.LocalDate;
import java.time.LocalTime;
import java.time.ZonedDateTime;
import java.time.temporal.TemporalAdjusters;

final class UsageReportSchedule {
    private UsageReportSchedule() {}

    static LocalDate latestEnd(ZonedDateTime now, int minuteOfDay, boolean weekly) {
        LocalDate due = now.toLocalDate();
        if (weekly) due = due.with(TemporalAdjusters.previousOrSame(DayOfWeek.MONDAY));
        var scheduled = due.atTime(LocalTime.ofSecondOfDay(minuteOfDay * 60L)).atZone(now.getZone());
        if (now.isBefore(scheduled)) due = due.minusDays(weekly ? 7 : 1);
        return due.minusDays(1);
    }
    static boolean dailyExpired(LocalDate end, ZonedDateTime now) {
        return end.isBefore(now.toLocalDate().minusDays(1));
    }

    static boolean dailyDue(LocalDate end, ZonedDateTime now, int minuteOfDay) {
        return end.equals(now.toLocalDate().minusDays(1)) && end.equals(latestEnd(now, minuteOfDay, false));
    }


    static LocalDate start(LocalDate end, boolean weekly) {
        return weekly ? end.minusDays(6) : end;
    }
}
