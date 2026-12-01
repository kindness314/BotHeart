package org.botheart.companion;

import java.time.Instant;
import java.time.ZoneId;
import java.util.List;
import java.util.Set;
import static org.botheart.companion.FocusRule.Kind.*;

public final class LocalMonitorRulesTest {
    private static final long MINUTE = 60_000;

    public static void main(String[] args) {
        studyCountsDisjointUseAfterItsStart();
        studyStopsAtExamEvenWithALaterCheck();
        studyCarriesUsageAcrossRestart();
        onlyUnfinishedLocalStudyCanResume();
        studyStopReportWaitsForLocalReconciliation();
        onlyUnexpiredStudyTasksCanBeStarted();
        studyAlertsAfterThreeMinutesOfCombinedUsage();
        studyStopWithoutPauseEndsCounting();
        studyIgnoresExemptedSystemPackages();
        bedtimeResetsOnLockAndScreenOff();
        bedtimeBreaksContinuityAcrossDeviceRestart();
        bedtimeAccumulatesAcrossAppSwitchesAndBatches();
        bedtimeUsesTheSameNightAcrossMidnight();
        bedtimeBoundsFollowTheDeviceTimeZone();
        customThresholdsAndSleepWindows();
        watchdogNotifiesOncePerInterruption();
        defaultsRecognizeKnownStudyApps();
        System.out.println("Local monitor rules passed");
    }

    private static void studyCountsDisjointUseAfterItsStart() {
        var rule = FocusRule.study(MINUTE, 20 * MINUTE, Set.of("notes", "ai"));
        var events = List.of(event(0, RESUME, "game"), event(3, PAUSE, "game"),
                event(3, RESUME, "notes"), event(5, LOCK, null), event(6, RESUME, "video"),
                event(10, UNLOCK, null), event(12, PAUSE, "video"), event(12, RESUME, "ai"),
                event(15, RESUME, "games"));
        check(rule.usedMillis(events, 15 * MINUTE) == 4 * MINUTE, "pre-start, locked and exempt intervals are excluded");
        check(rule.usedMillis(events, 16 * MINUTE) == 5 * MINUTE, "disjoint non-exempt intervals reach five minutes");
    }

    private static void studyStopsAtExamEvenWithALaterCheck() {
        var rule = FocusRule.study(MINUTE, 4 * MINUTE, Set.of());
        check(rule.usedMillis(List.of(event(0, RESUME, "video")), 8 * MINUTE) == 3 * MINUTE,
                "an exam less than five minutes away still accepts a study session and clips it at exam time");
    }

    private static void studyCarriesUsageAcrossRestart() {
        var before = FocusRule.study(0, 20 * MINUTE, Set.of()).meter();
        before.advance(List.of(event(0, RESUME, "game")), 3 * MINUTE);
        var after = FocusRule.study(10 * MINUTE, 20 * MINUTE, Set.of()).meter(before.usedMillis());
        after.advance(List.of(event(10, RESUME, "game")), 12 * MINUTE);
        check(after.usedMillis() == 5 * MINUTE, "restored study keeps saved usage and excludes the gap");
    }

    private static void onlyUnfinishedLocalStudyCanResume() {
        check(StudyLifecycle.canRestore("active"), "an interrupted foreground service can restore its active study");
        check(StudyLifecycle.canRestore("interrupted"), "a legacy interrupted study is still recoverable");
        check(StudyLifecycle.canRestore("permission"), "a permission pause is recoverable");
        check(!StudyLifecycle.canRestore("stopped"), "an explicit stop cannot be undone by service restart");
        check(!StudyLifecycle.canRestore("ended"), "an ended study cannot resume after a clock change");
    }

    private static void studyStopReportWaitsForLocalReconciliation() {
        check(!StudyLifecycle.shouldReportStopped("active", "exam", "exam"), "study can resume after restart");
        check(!StudyLifecycle.shouldReportStopped("pending", "exam", "exam"), "queued study can still start");
        check(!StudyLifecycle.shouldReportStopped("permission", "exam", "exam"), "study can resume after permission is restored");
        check(!StudyLifecycle.shouldReportStopped("interrupted", "exam", "exam"), "interruption alone does not end the remote study");
        check(StudyLifecycle.shouldReportStopped("stopped", "exam", "exam"), "explicit local stop is reported");
        check(StudyLifecycle.shouldReportStopped("ended", "exam", "exam"), "an expired local session can be reconciled");
        check(!StudyLifecycle.shouldReportStopped("stopped", "next", "exam"), "another task's stop does not end this one");
    }

    private static void onlyUnexpiredStudyTasksCanBeStarted() {
        check(StudyLifecycle.canStart("pending", 20, 10), "a pending study task can start");
        check(StudyLifecycle.canStart("started", 20, 10), "a started task can resume on this phone");
        check(!StudyLifecycle.canStart("started", 10, 10), "a started task cannot resume at expiry");
        check(!StudyLifecycle.canStart("stopped", 20, 10), "a stopped task cannot resume");
    }

    private static void studyAlertsAfterThreeMinutesOfCombinedUsage() {
        var rule = FocusRule.study(0, 20 * MINUTE, Set.of("notes"));
        var events = List.of(event(0, RESUME, "game"), event(1, PAUSE, "game"),
                event(1, RESUME, "notes"), event(3, PAUSE, "notes"), event(3, RESUME, "video"));
        long target = rule.studyTarget(0);
        check(rule.usedMillis(events, 5 * MINUTE) < target, "exactly three minutes does not trigger a reminder");
        check(rule.usedMillis(events, 5 * MINUTE + 1) == target,
                "combined foreground usage crosses three minutes across app switches");
        check(rule.threshold() == target, "the study rule uses the same threshold as the service");
        check(rule.studyTarget(1) == 6 * MINUTE + 1, "later reminders retain the cumulative interval");
    }

    private static void studyStopWithoutPauseEndsCounting() {
        var rule = FocusRule.study(0, 20 * MINUTE, Set.of());
        check(rule.usedMillis(List.of(event(1, RESUME, "game"), event(2, STOP, "game")), 10 * MINUTE) == MINUTE,
                "a stopped app contributes only until its stop event");
    }

    private static void studyIgnoresExemptedSystemPackages() {
        var events = List.of(event(0, RESUME, "home"));
        check(FocusRule.study(0, 20 * MINUTE, Set.of("home")).usedMillis(events, 10 * MINUTE) == 0,
                "the launcher does not count toward the study reminder");
        check(FocusRule.study(0, 20 * MINUTE, Set.of()).usedMillis(events, 10 * MINUTE) == 10 * MINUTE,
                "unexempted activity still counts");
    }

    private static void bedtimeResetsOnLockAndScreenOff() {
        var rule = FocusRule.bedtime(MINUTE, 30 * MINUTE);
        var events = List.of(event(0, SCREEN_ON, null), event(4, LOCK, null), event(10, UNLOCK, null),
                event(14, SCREEN_OFF, null), event(18, SCREEN_ON, null));
        check(rule.usedMillis(events, 22 * MINUTE) == 4 * MINUTE, "two kinds of inactivity both reset bedtime continuity");
        check(rule.usedMillis(events, 23 * MINUTE) == 5 * MINUTE, "bedtime reaches five consecutive active minutes");
    }

    private static void bedtimeAccumulatesAcrossAppSwitchesAndBatches() {
        var meter = FocusRule.bedtime(MINUTE, 30 * MINUTE).meter();
        meter.advance(List.of(event(0, SCREEN_ON, null), event(2, RESUME, "reader")), 3 * MINUTE);
        check(meter.usedMillis() == 2 * MINUTE, "first batch counts only after the bedtime boundary");
        meter.advance(List.of(event(3, PAUSE, "reader"), event(4, RESUME, "browser")), 6 * MINUTE);
        check(meter.usedMillis() == 5 * MINUTE, "continuity survives app transitions and incremental samples");
    }

    private static void bedtimeBreaksContinuityAcrossDeviceRestart() {
        var rule = FocusRule.bedtime(MINUTE, 30 * MINUTE);
        var events = List.of(event(0, SCREEN_ON, null), event(4, RESET, null),
                event(8, RESET, null), event(10, SCREEN_ON, null));
        check(rule.usedMillis(events, 13 * MINUTE) == 3 * MINUTE,
                "device restart breaks continuity and inactive startup time does not count");
    }

    private static void bedtimeUsesTheSameNightAcrossMidnight() {
        var zone = ZoneId.of("Asia/Shanghai");
        var night = BedtimeWindow.at(instant("2026-11-26T15:30:00Z"), zone);
        var afterMidnight = BedtimeWindow.at(instant("2026-11-26T16:30:00Z"), zone);
        check(night.equals(afterMidnight), "midnight stays in the same bedtime window");
        check(night.end() == instant("2026-11-26T22:00:00Z"), "bedtime ends at 06:00 local time");
        var next = BedtimeWindow.at(instant("2026-11-26T22:00:00Z"), zone);
        check(next.start() == instant("2026-11-27T15:30:00Z"), "the next recurring window starts at 23:30");
    }

    private static void bedtimeBoundsFollowTheDeviceTimeZone() {
        var zone = ZoneId.of("America/New_York");
        var night = BedtimeWindow.at(instant("2026-11-01T03:35:00Z"), zone);
        check(night.start() == instant("2026-11-01T03:30:00Z"), "bedtime starts at 23:30 before a clock change");
        check(night.end() == instant("2026-11-01T11:00:00Z"), "bedtime ends at 06:00 after a clock change");
    }

    private static void customThresholdsAndSleepWindows() {
        var study = FocusRule.study(0, 20 * MINUTE, Set.of(), 7);
        check(study.threshold() == 7 * MINUTE + 1, "study requires strictly more than its configured threshold");
        check(study.studyTarget(1) == 14 * MINUTE + 1, "repeat reminders use the session interval");
        check(FocusRule.bedtime(0, 20 * MINUTE, 8).threshold() == 8 * MINUTE, "sleep uses its own threshold");
        var zone = ZoneId.of("UTC");
        long now = instant("2026-11-28T01:00:00Z");
        var overnight = BedtimeWindow.at(now, zone, 22 * 60, 2 * 60);
        check(overnight.start() == instant("2026-11-27T22:00:00Z"), "overnight window starts on the previous day");
        check(overnight.end() == instant("2026-11-28T02:00:00Z"), "overnight window ends on the selected end time");
        var daytime = BedtimeWindow.at(now, zone, 1 * 60, 2 * 60);
        check(daytime.start() == now && daytime.end() == overnight.end(), "same-day windows do not span midnight");
        check(BedtimeWindow.at(daytime.end(), zone, 60, 120).start() == instant("2026-11-29T01:00:00Z"),
                "a same-day window is exclusive at its end");
        check(BedtimeWindow.validSettings(1320, 120, 8), "a valid overnight setting is accepted");
        check(!BedtimeWindow.validSettings(60, 60, 8) && !BedtimeWindow.validSettings(60, 65, 6),
                "equal endpoints and unreachable thresholds are rejected");
    }


    private static void watchdogNotifiesOncePerInterruption() {
        check("bedtime".equals(MonitorRecovery.noticeSection(true, false, false, false, false)),
                "an enabled bedtime monitor that did not resume needs a recovery notice");
        check("study".equals(MonitorRecovery.noticeSection(true, true, true, false, false)),
                "a healthy bedtime monitor does not hide an interrupted study monitor");
        check(MonitorRecovery.noticeSection(true, false, false, false, true) == null,
                "a later watchdog run does not repeat the same interruption notice");
        check(MonitorRecovery.noticeSection(true, true, true, true, false) == null,
                "healthy monitors need no recovery notice");
        check(MonitorRecovery.noticeSection(false, false, false, false, false) == null,
                "disabled and expired monitors need no recovery notice");
    }

    private static void defaultsRecognizeKnownStudyApps() {
        check(StudyExceptions.AI.keySet().containsAll(Set.of("com.openai.chatgpt", "com.deepseek.chat", "com.moonshot.kimichat")),
                "known AI apps are exempt by default");
        check(StudyExceptions.OTHER.keySet().containsAll(Set.of("com.netease.cloudmusic", "org.botheart.companion",
                "com.baidu.homework", "com.tailscale.ipn")), "music, companion, homework and VPN packages are exempt by default");
        check(StudyExceptions.isM78("personal.launcher", "M78"), "M78 is recognized by visible label");
        check(StudyExceptions.isM78("org.example.m78", "Personal app"), "M78 is recognized by package component");
        check(!StudyExceptions.isM78("org.example.m780", "Other app"), "unrelated app packages are not exempt");
    }

    private static FocusRule.Event event(long minute, FocusRule.Kind kind, String pkg) {
        return new FocusRule.Event(minute * MINUTE, kind, pkg, null);
    }

    private static long instant(String value) { return Instant.parse(value).toEpochMilli(); }

    private static void check(boolean ok, String name) {
        if (!ok) throw new AssertionError(name);
    }
}
