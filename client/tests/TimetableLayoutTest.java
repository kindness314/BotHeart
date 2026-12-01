package org.botheart.companion;

import java.time.LocalDate;
import java.util.List;
import kotlin.Unit;
import org.junit.Test;
import static org.junit.Assert.*;

public class TimetableLayoutTest {
    private static final LocalDate DAY = LocalDate.of(2026, 11, 30);
    private static final List<TimetableBand> SCHOOL = List.of(
            new TimetableBand("1", 480, 525), new TimetableBand("2", 530, 575));

    private static TimetableItem event(int start, Integer end) {
        return new TimetableItem("日程", "", DAY, start, end, "个人日程", false, () -> Unit.INSTANCE);
    }

    @Test public void schoolGridOnlyUsesFormalPeriods() {
        var before = event(459 * 60, 470 * 60);
        var between = event(525 * 60, 530 * 60);
        var after = event(605 * 60, null);
        var spanning = event(524 * 60, 531 * 60);
        var rows = WeeklyTimetableKt.timetableBands(TimetableScale.School, SCHOOL);
        assertEquals(SCHOOL, rows);
        for (var outside : List.of(before, between, after)) {
            assertNull(WeeklyTimetableKt.timetableSpan(rows, outside));
        }
        assertNotNull(WeeklyTimetableKt.timetableSpan(rows, spanning));
    }

    @Test public void positionsWithinTheSameRowFollowClockTime() {
        var rows = List.of(new TimetableBand("", 1080, 1440));
        var first = WeeklyTimetableKt.timetableSpan(rows, event(1080 * 60, 1090 * 60));
        var last = WeeklyTimetableKt.timetableSpan(rows, event(1425 * 60, null));
        assertEquals(0f, first.getStart(), 0.001f);
        assertEquals(10f / 360, first.getEnd(), 0.001f);
        assertEquals(345f / 360, last.getStart(), 0.001f);
        assertTrue(last.getEnd() > last.getStart());
        assertNull(WeeklyTimetableKt.timetableSpan(rows, event(1000 * 60, 1080 * 60)));
    }

    @Test public void hourlyGridHasAllHoursAvailable() {
        var rows = WeeklyTimetableKt.timetableBands(TimetableScale.Hour, SCHOOL);
        assertEquals(24, rows.size());
        assertEquals(0, rows.get(0).getStart());
        assertEquals(1440, rows.get(rows.size() - 1).getEnd());
        var folded = WeeklyTimetableKt.visibleHourlyBands(rows, List.of());
        assertEquals(480, folded.get(0).getStart());
        assertEquals(1260, folded.get(folded.size() - 1).getEnd());
    }

    @Test public void collapsedHoursAlwaysIncludeEventsOutsideTheDefaultDay() {
        var events = List.of(event(6 * 3600 + 10, 8 * 3600), event(23 * 3600 + 50, null));
        var rows = WeeklyTimetableKt.timetableBands(TimetableScale.Hour, SCHOOL);
        var folded = WeeklyTimetableKt.visibleHourlyBands(rows, events);
        assertEquals(360, folded.get(0).getStart());
        assertEquals(1440, folded.get(folded.size() - 1).getEnd());
        for (var dayEvent : events) assertNotNull(WeeklyTimetableKt.timetableSpan(folded, dayEvent));
    }
}
