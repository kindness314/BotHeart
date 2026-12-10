package org.botheart.companion

import java.time.LocalDate
import java.time.LocalTime
import java.time.OffsetDateTime
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CalendarAgendaTest {
    @Test
    fun titleEditsKeepExactCrossDayEndpoints() {
        val start = OffsetDateTime.parse("2030-06-12T23:00:15+08:00")
        val end = OffsetDateTime.parse("2030-06-13T01:00:45+08:00")
        assertEquals(start, agendaEditedTime(start, LocalDate.of(2030, 6, 12), LocalTime.of(23, 0)))
        assertEquals(end, agendaEditedTime(end, LocalDate.of(2030, 6, 13), LocalTime.of(1, 0)))
        assertEquals(OffsetDateTime.parse("2030-06-14T02:20:00+08:00"),
            agendaEditedTime(end, LocalDate.of(2030, 6, 14), LocalTime.of(2, 20)))
    }

    @Test
    fun futureCompletedPersonalEventsAreReadOnlyAndInactive() {
        val start = OffsetDateTime.parse("2030-06-12T23:00:00+08:00")
        val active = CalendarEvent("event", "交作业", start.toLocalDate(), start, null, "", AgendaEventMetadata(),
            personal = true, online = false, cancelled = false, completedAt = null, deadline = true,
            reminders = CalendarReminders(null, null, emptyList()))
        val completed = active.copy(completedAt = start.minusDays(1))
        assertTrue(active.active && active.editable)
        assertFalse(completed.active)
        assertFalse(completed.editable)
    }

    @Test
    fun snoozedAndRuleOnlyRemindersDescribeTheConfiguredTimes() {
        val rules = listOf(CalendarReminderRule(3, 1, "20:00"), CalendarReminderRule(0, 0, "08:00"))
        val snoozed = CalendarReminders(15, OffsetDateTime.parse("2030-06-12T22:30:00+08:00"), rules)
        assertEquals(listOf("固定提醒已延后至 6月12日 22:30", "提前 3–1 天每天 20:00 提醒", "当天 08:00 提醒"),
            snoozed.labels(deadline = true))
        assertEquals(listOf("提前 3–1 天每天 20:00 提醒", "当天 08:00 提醒"),
            snoozed.copy(minutes = null, snoozedUntil = null).labels(deadline = true))
    }
}
