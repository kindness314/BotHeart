package org.botheart.companion;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.time.Instant;
import java.time.ZoneId;
import org.junit.Test;

public final class CompanionWidgetAndActionTest {
    @Test
    public void formatsClockAndNextCachedEvent() {
        assertEquals("23:30", CompanionWidgetProvider.formatClock(23 * 60 + 30));
        assertEquals("02:00", CompanionWidgetProvider.formatClock(120));

        ZoneId zone = ZoneId.of("Asia/Shanghai");
        long nowMs = Instant.parse("2026-12-12T01:00:00Z").toEpochMilli(); // 09:00 CST
        String json = """
                {
                  "events": [
                    {"title": "已取消课", "starts_at": "2026-12-12T10:00:00+08:00", "cancelled": true},
                    {"title": "计算机网络", "starts_at": "2026-12-12T14:00:00+08:00", "location": "三教301"},
                    {"title": "操作系统", "starts_at": "2026-12-12T10:05:00+08:00", "location": "四教202"}
                  ]
                }
                """;
        var next = CompanionWidgetProvider.nextEventSummary(json, nowMs, zone);
        assertNotNull(next);
        assertTrue(next.label().contains("10:05"));
        assertTrue(next.label().contains("操作系统"));
        assertTrue(next.label().contains("四教202"));

        assertNull(CompanionWidgetProvider.nextEventSummary("{\"events\":[]}", nowMs, zone));
    }
}
