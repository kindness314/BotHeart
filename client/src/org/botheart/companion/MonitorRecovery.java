package org.botheart.companion;

final class MonitorRecovery {
    private MonitorRecovery() {}

    static String noticeSection(boolean bedtimeEnabled, boolean studyInProgress,
                                boolean bedtimeLive, boolean studyLive, boolean alreadyNotified) {
        if (alreadyNotified) return null;
        if (studyInProgress && !studyLive) return "study";
        return bedtimeEnabled && !bedtimeLive ? "bedtime" : null;
    }
}
