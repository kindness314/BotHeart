package org.botheart.companion;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.time.Instant;
import java.time.ZoneId;
import org.json.JSONObject;
import org.junit.Test;

public final class CompanionWidgetAndActionTest {
    @Test
    public void formatsClockAndParsesRealAgendaCacheSchema() {
        assertEquals("23:30", CompanionWidgetProvider.formatClock(23 * 60 + 30));
        assertEquals("02:00", CompanionWidgetProvider.formatClock(120));

        ZoneId zone = ZoneId.of("Asia/Shanghai");
        long nowMs = Instant.parse("2026-12-12T01:00:00Z").toEpochMilli(); // 09:00 CST
        // Real /companion/v1/agenda cache structure: ISO completed_at & malformed starts_at must be skipped cleanly
        String realSchemaJson = """
                {
                  "personal": [
                    {"title": "已取消会议", "starts_at": "2026-12-12T09:30:00+08:00", "cancelled": true},
                    {"title": "提前完成的任务", "starts_at": "2026-12-12T09:20:00+08:00", "completed_at": "2026-12-12T08:50:00+08:00"},
                    {"title": "时间格式坏了的事件", "starts_at": "not-a-timestamp"},
                    {"title": "小组讨论", "starts_at": "2026-12-12T14:00:00+08:00", "location": "图书馆"}
                  ],
                  "campus": {
                    "status": "current",
                    "events": [
                      {"title": "操作系统", "starts_at": "2026-12-12T10:05:00+08:00", "location": "四教202"}
                    ]
                  }
                }
                """;
        var next = CompanionWidgetProvider.nextEventSummary(realSchemaJson, nowMs, zone);
        assertNotNull(next);
        assertTrue(next.label().contains("10:05"));
        assertTrue(next.label().contains("操作系统"));
        assertTrue(next.label().contains("四教202"));

        assertNull(CompanionWidgetProvider.nextEventSummary("{\"personal\":[],\"campus\":{\"events\":[]}}", nowMs, zone));
    }

    @Test
    public void sleepResponseClassifiesActiveCycleVsOutsideWindow() throws Exception {
        JSONObject active = new JSONObject().put("state", new JSONObject().put("asleep_cycle", "2026-12-12"));
        assertEquals(BedtimePresenceReporter.SleepReportResult.SUCCESS,
                BedtimePresenceReporter.classifySleepResponse(active));

        JSONObject outside = new JSONObject().put("state", new JSONObject().put("asleep_cycle", JSONObject.NULL));
        assertEquals(BedtimePresenceReporter.SleepReportResult.OUTSIDE_WINDOW,
                BedtimePresenceReporter.classifySleepResponse(outside));

        assertEquals(BedtimePresenceReporter.SleepReportResult.FAILED,
                BedtimePresenceReporter.classifySleepResponse(new JSONObject()));
    }

    @Test
    public void quickReplyOutcomeRespectsReceiptStatus() throws Exception {
        String reqId = "11111111-1111-4111-8111-111111111111";
        JSONObject rejected = new JSONObject()
                .put("receipt", new JSONObject().put("request_id", reqId).put("status", "rejected"));
        String rejectedMsg = ChatReplyReceiver.formatQuickReplyOutcome(reqId, rejected);
        assertTrue(rejectedMsg.contains("暂未接收"));

        JSONObject completed = new JSONObject()
                .put("reply", "收到啦")
                .put("receipt", new JSONObject().put("request_id", reqId).put("status", "completed"));
        assertEquals("收到啦", ChatReplyReceiver.formatQuickReplyOutcome(reqId, completed));
    }
}
