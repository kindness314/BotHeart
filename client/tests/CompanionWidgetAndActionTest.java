package org.botheart.companion;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.io.IOException;
import java.time.Instant;
import java.time.ZoneId;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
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
        JSONObject missingKeyResp = new JSONObject().put("state", new JSONObject().put("in_use", true));
        assertEquals(BedtimePresenceReporter.WakeReportResult.FAILED,
                BedtimePresenceReporter.classifyWakeResponse(missingKeyResp));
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

        // P1-R07 receipt finality & NotSent retry hint
        assertTrue(QuickReplyJobService.isTerminalReceipt(ChatReceipt.COMPLETED));
        assertTrue(QuickReplyJobService.isTerminalReceipt(ChatReceipt.ACCEPTED));
        assertTrue(QuickReplyJobService.isTerminalReceipt(ChatReceipt.REJECTED));
        assertFalse(QuickReplyJobService.isTerminalReceipt(ChatReceipt.UNCONFIRMED));
        assertFalse(QuickReplyJobService.isTerminalReceipt(ChatReceipt.UNKNOWN));
        JSONObject pendingResp = new JSONObject()
                .put("receipt", new JSONObject().put("request_id", reqId).put("status", "pending"));
        assertEquals(ChatReceipt.UNCONFIRMED, ChatReplyReceiver.resolveQuickReplyReceipt(reqId, pendingResp));
        assertTrue(QuickReplyJobService.errorHintForNotSent(0, false).contains("未发送"));
        assertTrue(QuickReplyJobService.errorHintForNotSent(0, true).contains("结果未明"));
        assertTrue(QuickReplyJobService.errorHintForNotSent(1, true).contains("结果未明"));

        // #03 / P1-F06 QuickReplyJobService queue round-trip preserves pairing_gen, scope, request_id, attempts & dispatched
        var items = List.of(
                new QuickReplyJobService.PendingReply(reqId, "p7", "scope-a", "晚安", 123456L, 0, true),
                new QuickReplyJobService.PendingReply("22222222-2222-4222-8222-222222222222", "p7", "scope-a", "明天见", 123457L, 0, false)
        );
        String encoded = QuickReplyJobService.encodeQueue(items);
        var decoded = QuickReplyJobService.decodeQueue(encoded);
        assertEquals(2, decoded.size());
        assertEquals(reqId, decoded.get(0).requestId());
        assertEquals("p7", decoded.get(0).pairingGen());
        assertEquals("scope-a", decoded.get(0).scope());
        assertEquals("晚安", decoded.get(0).text());
        assertEquals(0, decoded.get(0).attempts());
        assertTrue(decoded.get(0).dispatched());
        assertFalse(decoded.get(1).dispatched());
        assertTrue(decoded.get(1).markedDispatched().dispatched());
        assertEquals(1, decoded.get(0).withAttemptIncremented().attempts());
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
    public void studyBackgroundSyncHelpersHandleRemoteStopAndPermanentRejection() throws Exception {
        long now = 1_700_000_000_000L;
        long futureEnd = now + 30 * 60_000L;
        // R2-14 remote stopped or absent while local active -> stop local in background
        var stoppedRemote = new StudyTask("st-1", "高数", futureEnd, "stopped", "qq");
        assertTrue(StudyInboxJob.shouldStopLocalFromBackground(FocusStore.ACTIVE, "st-1", futureEnd, now, stoppedRemote));
        assertTrue(StudyInboxJob.shouldStopLocalFromBackground(FocusStore.ACTIVE, "st-1", futureEnd, now, null));

        var runningRemote = new StudyTask("st-1", "高数", futureEnd, "started", "qq");
        assertFalse(StudyInboxJob.shouldStopLocalFromBackground(FocusStore.ACTIVE, "st-1", futureEnd, now, runningRemote));

        // P1-10 snapshot guard prevents stale GET response from stopping a newer task or pairing
        assertTrue(StudyInboxJob.snapshotStillMatches("p3", "p3", "st-1", "st-1", futureEnd, futureEnd));
        assertFalse(StudyInboxJob.snapshotStillMatches("p3", "p3", "st-1", "st-2", futureEnd, futureEnd));
        assertFalse(StudyInboxJob.snapshotStillMatches("p3", "p4", "st-1", "st-1", futureEnd, futureEnd));
        assertFalse(StudyInboxJob.snapshotStillMatches("p3", "p3", "st-1", "st-1", futureEnd, futureEnd + 1000L));

        // P2-F02 only explicit study:null allows absent stop; empty {} (HTTP 204) & malformed non-null study must NOT stop local
        assertTrue(StudyInboxJob.allowsRemoteReconcile(new JSONObject().put("study", JSONObject.NULL), null));
        assertFalse(StudyInboxJob.allowsRemoteReconcile(new JSONObject(), null));
        assertFalse(StudyInboxJob.allowsRemoteReconcile(
                new JSONObject().put("study", new JSONObject().put("id", "st-1").put("status", "future_unknown")),
                null));

        // Permanent rejection clears stop sync queue; transient IO error keeps retrying
        assertTrue(StudyStopSyncJob.shouldClearAfterFailure(new ChatConnection.Failure(409, "conflict")));
        assertTrue(StudyStopSyncJob.shouldClearAfterFailure(new ChatConnection.Failure(404, "not_found")));
        assertFalse(StudyStopSyncJob.shouldClearAfterFailure(new ChatConnection.Failure(503, "unavailable")));
        assertFalse(StudyStopSyncJob.shouldClearAfterFailure(new IOException("timeout")));
    }

    /** 模拟 AOSP SharedPreferencesImpl.commit()：即使磁盘写入失败返回 false，也会先修改进程内内存映射。 */
    private static final class DirtyMemoryQueueStorage implements QuickReplyJobService.QueueStorage {
        String memItems = "";
        String memUnconfirmed = "";
        String diskItems = "";
        String diskUnconfirmed = "";
        boolean failDiskWrite = false;

        @Override public String getItems() { return memItems; }
        @Override public String getUnconfirmed() { return memUnconfirmed; }

        @Override
        public boolean commitItems(String itemsJson) {
            memItems = itemsJson;
            if (failDiskWrite) return false;
            diskItems = itemsJson;
            return true;
        }

        @Override
        public boolean commitItemsAndUnconfirmed(String itemsJson, String unconfirmedJson) {
            memItems = itemsJson;
            memUnconfirmed = unconfirmedJson;
            if (failDiskWrite) return false;
            diskItems = itemsJson;
            diskUnconfirmed = unconfirmedJson;
            return true;
        }
    }

    @Test
    public void quickReplyCommitFailureRollsBackMemoryAndRetriesSafely() {
        String reqId = "33333333-3333-4333-8333-333333333333";
        var item = new QuickReplyJobService.PendingReply(reqId, "p9", "scope-z", "晚安", 1_700_000_000_000L, 0, false);
        var storage = new DirtyMemoryQueueStorage();
        storage.commitItems(QuickReplyJobService.encodeQueue(List.of(item)));
        Set<String> diskConfirmed = new HashSet<>();

        // P1-02 Case A: commit() fails on disk -> must roll back memory AND second retry must STILL refuse send!
        storage.failDiskWrite = true;
        assertFalse(QuickReplyJobService.persistMarkDispatched(storage, diskConfirmed, reqId));
        assertFalse(QuickReplyJobService.decodeQueue(storage.getItems()).get(0).dispatched());
        assertFalse(diskConfirmed.contains(reqId));
        // Second retry in the SAME process while disk still failing MUST NOT short-circuit on dirty memory
        assertFalse(QuickReplyJobService.persistMarkDispatched(storage, diskConfirmed, reqId));
        assertFalse(QuickReplyJobService.decodeQueue(storage.getItems()).get(0).dispatched());

        // Disk recovers -> succeeds and confirms
        storage.failDiskWrite = false;
        assertTrue(QuickReplyJobService.persistMarkDispatched(storage, diskConfirmed, reqId));
        assertTrue(QuickReplyJobService.decodeQueue(storage.diskItems).get(0).dispatched());
        assertTrue(diskConfirmed.contains(reqId));

        // P1-02 Case B: parkUnconfirmed commit() fails on disk -> memory MUST roll back so item remains in active queue!
        var dispatchedItem = QuickReplyJobService.decodeQueue(storage.getItems()).get(0);
        storage.failDiskWrite = true;
        assertFalse(QuickReplyJobService.persistParkUnconfirmed(storage, diskConfirmed, dispatchedItem));
        assertEquals(1, QuickReplyJobService.decodeQueue(storage.getItems()).size());
        assertEquals(reqId, QuickReplyJobService.decodeQueue(storage.getItems()).get(0).requestId());
        assertTrue(QuickReplyJobService.decodeQueue(storage.getUnconfirmed()).isEmpty());

        // Disk recovers -> transfer succeeds cleanly: active queue empty, unconfirmed has item
        storage.failDiskWrite = false;
        assertTrue(QuickReplyJobService.persistParkUnconfirmed(storage, diskConfirmed, dispatchedItem));
        assertTrue(QuickReplyJobService.decodeQueue(storage.diskItems).isEmpty());
        var parked = QuickReplyJobService.decodeQueue(storage.diskUnconfirmed);
        assertEquals(1, parked.size());
        assertEquals(reqId, parked.get(0).requestId());
        assertTrue(parked.get(0).dispatched());
    }

    @Test
    public void quickReplyInvalidCleanupBackoffOnCommitFailure() {
        String reqId = "44444444-4444-4444-8444-444444444444";
        var item = new QuickReplyJobService.PendingReply(reqId, "old-gen", "scope-old", "过期消息", 1_700_000_000_000L, 0, false);
        var storage = new DirtyMemoryQueueStorage();
        storage.commitItems(QuickReplyJobService.encodeQueue(List.of(item)));
        Set<String> diskConfirmed = new HashSet<>(Set.of(reqId));

        // P1-03: MISMATCH / Corrupt cleanup commit() fails while still current run -> MUST request backoff (true) and roll back memory!
        storage.failDiskWrite = true;
        assertTrue(QuickReplyJobService.persistCleanupInvalidItemOrBackoff(storage, diskConfirmed, reqId, true));
        assertEquals(1, QuickReplyJobService.decodeQueue(storage.getItems()).size());
        assertEquals(reqId, QuickReplyJobService.decodeQueue(storage.getItems()).get(0).requestId());

        // If run has already stopped -> do NOT request backoff (false), still roll back memory
        assertFalse(QuickReplyJobService.persistCleanupInvalidItemOrBackoff(storage, diskConfirmed, reqId, false));
        assertEquals(1, QuickReplyJobService.decodeQueue(storage.getItems()).size());

        // Disk recovers -> removes invalid head cleanly, clears diskConfirmed, returns false (continue loop)
        storage.failDiskWrite = false;
        assertFalse(QuickReplyJobService.persistCleanupInvalidItemOrBackoff(storage, diskConfirmed, reqId, true));
        assertTrue(QuickReplyJobService.decodeQueue(storage.diskItems).isEmpty());
        assertFalse(diskConfirmed.contains(reqId));

        // Already removed item -> returns false (no spurious backoff)
        assertFalse(QuickReplyJobService.persistCleanupInvalidItemOrBackoff(storage, diskConfirmed, reqId, true));
    }
}
