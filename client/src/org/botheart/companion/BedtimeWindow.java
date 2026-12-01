package org.botheart.companion;

import java.time.Instant;
import java.time.LocalDate;
import java.time.LocalTime;
import java.time.ZoneId;

record BedtimeWindow(LocalDate night, long start, long end) {
    static final int DEFAULT_START = 23 * 60 + 30;
    static final int DEFAULT_END = 6 * 60;

    static boolean validSettings(int start, int end, int threshold) {
        return start >= 0 && start < 1440 && end >= 0 && end < 1440
                && threshold > 0 && threshold < Math.floorMod(end - start, 1440);
    }

    /** The current night's window, or the next window during the day. */
    static BedtimeWindow at(long now, ZoneId zone) {
        return at(now, zone, DEFAULT_START, DEFAULT_END);
    }

    static BedtimeWindow at(long now, ZoneId zone, int startMinute, int endMinute) {
        LocalDate today = Instant.ofEpochMilli(now).atZone(zone).toLocalDate();
        LocalTime startTime = LocalTime.of(startMinute / 60, startMinute % 60);
        LocalTime endTime = LocalTime.of(endMinute / 60, endMinute % 60);
        boolean overnight = endMinute < startMinute;
        BedtimeWindow todayWindow = on(today, zone, startTime, endTime, overnight);
        if (overnight && now < todayWindow.start()) {
            BedtimeWindow prior = on(today.minusDays(1), zone, startTime, endTime, true);
            if (now < prior.end()) return prior;
        }
        return now < todayWindow.end() ? todayWindow : on(today.plusDays(1), zone, startTime, endTime, overnight);
    }

    private static BedtimeWindow on(LocalDate day, ZoneId zone, LocalTime from, LocalTime to, boolean overnight) {
        LocalDate endDay = overnight ? day.plusDays(1) : day;
        return new BedtimeWindow(day, day.atTime(from).atZone(zone).toInstant().toEpochMilli(),
                endDay.atTime(to).atZone(zone).toInstant().toEpochMilli());
    }
}
