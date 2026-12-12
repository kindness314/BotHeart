package org.botheart.companion;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.io.IOException;
import java.time.Instant;
import java.time.ZoneId;
import java.util.List;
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
    public void sleepAndWakeResponsesAndPayloadsWork() throws Exception {
        JSONObject active = new JSONObject().put("state", new JSONObject().put("asleep_cycle", "2026-12-12"));
        assertEquals(BedtimePresenceReporter.SleepReportResult.SUCCESS,
                BedtimePresenceReporter.classifySleepResponse(active));

        JSONObject outside = new JSONObject().put("state", new JSONObject().put("asleep_cycle", JSONObject.NULL));
        assertEquals(BedtimePresenceReporter.SleepReportResult.OUTSIDE_WINDOW,
                BedtimePresenceReporter.classifySleepResponse(outside));

        assertEquals(BedtimePresenceReporter.SleepReportResult.FAILED,
                BedtimePresenceReporter.classifySleepResponse(new JSONObject()));

        // #33 manual_sleep & manual_wake payloads + wake classification
        JSONObject sleepBody = BedtimePresenceReporter.buildManualSleepBody(23 * 60, 2 * 60, 1_700_000_000_000L);
        assertTrue(sleepBody.getBoolean("manual_sleep"));
        assertFalse(sleepBody.getBoolean("manual_wake"));
        assertFalse(sleepBody.getBoolean("in_use"));

        JSONObject wakeBody = BedtimePresenceReporter.buildManualWakeBody(23 * 60, 2 * 60);
        assertFalse(wakeBody.getBoolean("manual_sleep"));
        assertTrue(wakeBody.getBoolean("manual_wake"));
        assertTrue(wakeBody.getBoolean("in_use"));
        assertTrue(wakeBody.isNull("screen_off_since"));

        JSONObject wokeResp = new JSONObject().put("state", new JSONObject().put("manual_sleep_cycle", JSONObject.NULL));
        assertEquals(BedtimePresenceReporter.WakeReportResult.SUCCESS,
                BedtimePresenceReporter.classifyWakeResponse(wokeResp));
        JSONObject stillSleeping = new JSONObject().put("state", new JSONObject().put("manual_sleep_cycle", "2026-12-12"));
        assertEquals(BedtimePresenceReporter.WakeReportResult.FAILED,
                BedtimePresenceReporter.classifyWakeResponse(stillSleeping));
    }

    @Test
    public void quickReplyOutcomeAndPersistentQueueRoundTrip() throws Exception {
        String reqId = "11111111-1111-4111-8111-111111111111";
        JSONObject rejected = new JSONObject()
                .put("receipt", new JSONObject().put("request_id", reqId).put("status", "rejected"));
        String rejectedMsg = ChatReplyReceiver.formatQuickReplyOutcome(reqId, rejected);
        assertTrue(rejectedMsg.contains("暂未接收"));

        JSONObject completed = new JSONObject()
                .put("reply", "收到啦")
                .put("receipt", new JSONObject().put("request_id", reqId).put("status", "completed"));
        assertEquals("收到啦", ChatReplyReceiver.formatQuickReplyOutcome(reqId, completed));

        // #03 QuickReplyJobService queue round-trip preserves pairing_gen, scope & request_id
        var items = List.of(
                new QuickReplyJobService.PendingReply(reqId, "p7", "scope-a", "晚安", 123456L),
                new QuickReplyJobService.PendingReply("22222222-2222-4222-8222-222222222222", "p7", "scope-a", "明天见", 123457L)
        );
        String encoded = QuickReplyJobService.encodeQueue(items);
        var decoded = QuickReplyJobService.decodeQueue(encoded);
        assertEquals(2, decoded.size());
        assertEquals(reqId, decoded.get(0).requestId());
        assertEquals("p7", decoded.get(0).pairingGen());
        assertEquals("scope-a", decoded.get(0).scope());
        assertEquals("晚安", decoded.get(0).text());
        assertTrue(QuickReplyJobService.decodeQueue("not-json").isEmpty());
    }

    @Test
    public void quickActionTokenGuardAndMutatingClassification() {
        // #28 mutating vs read-only deep links & constant-time token authorization
        assertTrue(QuickActionActivity.isMutatingAction(QuickActionActivity.ACTION_SLEEP));
        assertTrue(QuickActionActivity.isMutatingAction(QuickActionActivity.ACTION_BEDTIME_TOGGLE));
        assertFalse(QuickActionActivity.isMutatingAction(QuickActionActivity.ACTION_CHAT));
        assertFalse(QuickActionActivity.isMutatingAction(QuickActionActivity.ACTION_CALENDAR));

        assertTrue(QuickActionActivity.isAuthorizedToken("secret-token-123", "secret-token-123"));
        assertFalse(QuickActionActivity.isAuthorizedToken("secret-token-123", "wrong-token"));
        assertFalse(QuickActionActivity.isAuthorizedToken("secret-token-123", ""));
        assertFalse(QuickActionActivity.isAuthorizedToken("", "secret-token-123"));
        assertEquals("botheart://action/sleep?token=abc123",
                QuickActionActivity.buildAuthorizedDeepLink("sleep", "abc123"));
    }

    @Test
    public void studyBackgroundSyncHelpersHandleRemoteStopAndPermanentRejection() {
        long now = 1_700_000_000_000L;
        long futureEnd = now + 30 * 60_000L;
        // R2-14 remote stopped or absent while local active -> stop local in background
        var stoppedRemote = new StudyTask("st-1", "高数", futureEnd, "stopped", "qq");
        assertTrue(StudyInboxJob.shouldStopLocalFromBackground(FocusStore.ACTIVE, "st-1", futureEnd, now, stoppedRemote));
        assertTrue(StudyInboxJob.shouldStopLocalFromBackground(FocusStore.ACTIVE, "st-1", futureEnd, now, null));

        var runningRemote = new StudyTask("st-1", "高数", futureEnd, "started", "qq");
        assertFalse(StudyInboxJob.shouldStopLocalFromBackground(FocusStore.ACTIVE, "st-1", futureEnd, now, runningRemote));

        // Permanent rejection clears stop sync queue; transient IO error keeps retrying
        assertTrue(StudyStopSyncJob.shouldClearAfterFailure(new ChatConnection.Failure(409, "conflict")));
        assertTrue(StudyStopSyncJob.shouldClearAfterFailure(new ChatConnection.Failure(404, "not_found")));
        assertFalse(StudyStopSyncJob.shouldClearAfterFailure(new ChatConnection.Failure(503, "unavailable")));
        assertFalse(StudyStopSyncJob.shouldClearAfterFailure(new IOException("timeout")));
    }
}
