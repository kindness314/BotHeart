package org.botheart.companion

import java.time.Instant
import java.time.ZoneId
import org.junit.Assert.assertEquals
import org.junit.Test

class CalendarBusyIntervalsTest {
    @Test
    fun clipsSortsAndMergesBusyTimesAtSecondPrecision() {
        val events = listOf(
            CalendarBusyOccurrence(17_200, 23_000),
            CalendarBusyOccurrence(1_000, 15_400),
            CalendarBusyOccurrence(15_400, 17_200),
            CalendarBusyOccurrence(13_000, 14_000),
            CalendarBusyOccurrence(5_000, 9_000),
            CalendarBusyOccurrence(19_000, 19_000),
            CalendarBusyOccurrence(20_200, 25_000),
        )

        assertEquals(listOf(CalendarBusyInterval(11, 20)), calendarBusyIntervals(events, 10_500, 20_200))
    }

    @Test
    fun keepsEarliestTwoHundredIntervalsAfterMerging() {
        val events = (0L..200L).reversed().map { index ->
            CalendarBusyOccurrence(index * 4_000, index * 4_000 + 2_000)
        } + CalendarBusyOccurrence(500, 1_500) + CalendarBusyOccurrence(797_000, 799_000)

        val result = calendarBusyIntervals(events, 0, 900_000)
        assertEquals(200, result.size)
        assertEquals(CalendarBusyInterval(0, 2), result.first())
        assertEquals(CalendarBusyInterval(796, 799), result.last())
    }

    @Test
    fun dropsOutOfWindowAndSubSecondIntervals() {
        val events = listOf(
            CalendarBusyOccurrence(1_000, 10_000),
            CalendarBusyOccurrence(11_001, 11_999),
            CalendarBusyOccurrence(20_000, 21_000),
        )

        assertEquals(emptyList<CalendarBusyInterval>(), calendarBusyIntervals(events, 10_000, 20_000))
    }

    @Test
    fun allDayInstancesUseLocalMidnightsAcrossDaylightSaving() {
        fun millis(value: String) = Instant.parse(value).toEpochMilli()
        val occurrence = CalendarBusyOccurrence(millis("2026-03-08T00:00:00Z"), millis("2026-03-09T00:00:00Z"))

        assertEquals(CalendarBusyOccurrence(millis("2026-03-08T05:00:00Z"), millis("2026-03-09T04:00:00Z")),
            occurrence.inLocalDates(ZoneId.of("America/New_York")))
    }
}
