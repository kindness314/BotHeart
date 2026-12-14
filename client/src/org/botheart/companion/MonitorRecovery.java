package org.botheart.companion;

final class MonitorRecovery {
    private MonitorRecovery() {}

    static String noticeSection(boolean bedtimeEnabled, boolean studyInProgress,
                                boolean bedtimeLive, boolean studyLive, boolean alreadyNotified) {
        return noticeSection(bedtimeEnabled, studyInProgress, false, bedtimeLive, studyLive, false, alreadyNotified);
    }

    static String noticeSection(boolean bedtimeEnabled, boolean studyInProgress, boolean keepAliveEnabled,
                                boolean bedtimeLive, boolean studyLive, boolean keepAliveLive, boolean alreadyNotified) {
        if (alreadyNotified) return null;
        if (studyInProgress && !studyLive) return "study";
        if (bedtimeEnabled && !bedtimeLive) return "bedtime";
        return keepAliveEnabled && !keepAliveLive ? "settings" : null;
    }
}
