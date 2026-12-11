package org.botheart.companion;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.time.LocalDateTime;
import java.time.ZoneId;
import org.junit.Before;
import org.junit.Test;

public final class BedtimePresenceReporterTest {
    private static final ZoneId ZONE = ZoneId.of("Asia/Shanghai");

    @Before
    public void setUp() {
        BedtimePresenceReporter.resetForTest();
    }

    @Test
    public void reportingWindowIncludesPreWindowGrace() {
        long at2320 = LocalDateTime.of(2026, 12, 10, 23, 20).atZone(ZONE).toInstant().toEpochMilli();
        long at2310 = LocalDateTime.of(2026, 12, 10, 23, 10).atZone(ZONE).toInstant().toEpochMilli();
        long at0030 = LocalDateTime.of(2026, 12, 11, 0, 30).atZone(ZONE).toInstant().toEpochMilli();
        BedtimeWindow win = BedtimeWindow.at(at2320, ZONE, 23 * 60 + 30, 6 * 60);
        assertTrue(BedtimePresenceReporter.inReportingWindow(win, at2320));
        assertFalse(BedtimePresenceReporter.inReportingWindow(win, at2310));
        assertTrue(BedtimePresenceReporter.inReportingWindow(win, at0030));
    }

    @Test
    public void shouldSendOnInitialStateAndForce() {
        long now = 1_797_000_000_000L;
        assertTrue(BedtimePresenceReporter.shouldSend(true, true, 0L, now, false));
        assertTrue(BedtimePresenceReporter.shouldSend(true, false, now - 650_000L, now, true));
    }
}
