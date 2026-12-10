package org.botheart.companion;

import static org.junit.Assert.*;
import static org.botheart.companion.StudyInboxJob.InboxAction.*;

import org.junit.Test;

public final class StudyLifecycleRegressionTest {
    private static final long NOW = 1_000;
    private static final long END = 2_000;

    @Test public void onlyTheCurrentUnexpiredTaskCanStart() {
        assertFalse(StudyLifecycle.canConfirmStart("a", "b", "pending", END, NOW));
        assertFalse(StudyLifecycle.canConfirmStart("a", "a", "stopped", END, NOW));
        assertFalse(StudyLifecycle.canConfirmStart("a", "a", "pending", NOW, NOW));
        assertTrue(StudyLifecycle.canConfirmStart("a", "a", "pending", END, NOW));
        assertTrue(StudyLifecycle.canConfirmStart("a", "a", "started", END, NOW));
    }

    @Test public void replacedLocalTaskIsStoppedAndAnExpiredOneMayDrainItsFinalSample() {
        assertTrue(StudyLifecycle.shouldStopLocal("active", "a", END, NOW, "b", "pending"));
        assertTrue(StudyLifecycle.shouldStopLocal("pending", "a", END, NOW, null, null));
        assertTrue(StudyLifecycle.shouldStopLocal("permission", "a", END, NOW, "a", "stopped"));
        assertFalse(StudyLifecycle.shouldStopLocal("active", "a", END, NOW, "a", "started"));
        assertFalse(StudyLifecycle.shouldStopLocal("active", "a", NOW, NOW, null, null));
    }

    @Test public void serverRejectionStopsTentativeStartButConnectivityFailureIsAmbiguous() {
        assertTrue(StudyLifecycle.startRejected(404));
        assertTrue(StudyLifecycle.startRejected(409));
        assertTrue(StudyLifecycle.startRejected(403));
        assertFalse(StudyLifecycle.startRejected(503));
    }

    @Test public void missingExpiredOrHandledTaskCancelsTheOldNotification() {
        assertEquals(CANCEL, StudyInboxJob.inboxAction(1, 1, true, null, "qq", NOW));
        assertEquals(CANCEL, StudyInboxJob.inboxAction(1, 1, true, task("pending", NOW), "qq", NOW));
        assertEquals(CANCEL, StudyInboxJob.inboxAction(1, 1, true, task("started", END), "qq", NOW));
        assertEquals(CANCEL, StudyInboxJob.inboxAction(1, 1, true,
                new StudyTask("app", "高等数学", END, "pending", "app"), "qq", NOW));
        assertEquals(POST, StudyInboxJob.inboxAction(1, 1, true, task("pending", END), "old", NOW));
        assertEquals(IGNORE, StudyInboxJob.inboxAction(1, 1, true, task("pending", END), "qq", NOW));
    }

    @Test public void anInFlightPollCannotRepublishOrClearAfterDisableAndReenable() {
        assertEquals(IGNORE, StudyInboxJob.inboxAction(1, 2, false, task("pending", END), "", NOW));
        assertEquals(IGNORE, StudyInboxJob.inboxAction(1, 3, true, task("pending", END), "", NOW));
        assertEquals(IGNORE, StudyInboxJob.inboxAction(1, 3, true, null, "", NOW));
        assertEquals(POST, StudyInboxJob.inboxAction(3, 3, true, task("pending", END), "", NOW));
    }

    private static StudyTask task(String status, long end) {
        return new StudyTask("qq", "高等数学", end, status, "qq");
    }
}
