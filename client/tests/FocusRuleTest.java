package org.botheart.companion;

import java.util.List;
import java.util.Set;
import static org.botheart.companion.FocusRule.Kind.*;

public class FocusRuleTest {
    private static FocusRule.Event event(long time, FocusRule.Kind kind, String app) {
        return new FocusRule.Event(time, kind, app, null);
    }

    public static void main(String[] args) {
        var rule = new FocusRule(100, 200, 60, Set.of("game", "video"));
        var events = List.of(event(80, RESUME, "game"), event(110, RESUME, "video"),
                event(120, PAUSE, "game"), event(140, SCREEN_OFF, null),
                event(160, RESUME, "game"), event(170, SCREEN_ON, null),
                event(180, RESUME, "game"), event(220, PAUSE, "game"));
        check(rule.usedMillis(events, 90) == 0, "before window");
        check(rule.usedMillis(events, 140) == 40, "overlap counts once");
        check(rule.usedMillis(events, 175) == 40, "screen off excludes time");
        check(rule.usedMillis(events, 199) == 59, "one below threshold");
        check(rule.usedMillis(events, 300) == 60, "stops at exam start");
        check(rule.usedMillis(List.of(event(110, RESUME, "notes")), 150) == 0, "unselected app");
        check(rule.usedMillis(List.of(event(110, RESUME, "game"), event(130, PAUSE, "game"),
                event(145, RESUME, "game")), 150) == 25, "app reentry");
        var twoWindows = List.of(
                new FocusRule.Event(105, RESUME, "game", "MainActivity"),
                new FocusRule.Event(110, RESUME, "game", "OtherActivity"),
                new FocusRule.Event(120, PAUSE, "game", "MainActivity"),
                new FocusRule.Event(140, PAUSE, "game", "OtherActivity"));
        check(rule.usedMillis(twoWindows, 150) == 35, "another activity of the selected app keeps counting");
        var sameActivity = List.of(
                new FocusRule.Event(105, RESUME, "game", "MainActivity"),
                new FocusRule.Event(110, RESUME, "game", "MainActivity"),
                new FocusRule.Event(120, PAUSE, "game", "MainActivity"));
        check(rule.usedMillis(sameActivity, 150) == 45, "another window of the same activity keeps counting");
        check(rule.usedMillis(List.of(event(110, RESUME, "game"), event(130, STOP, "game")), 150) == 20,
                "stop ends counting when Android skips pause");
        var stoppedWindow = List.of(
                new FocusRule.Event(105, RESUME, "game", "MainActivity"),
                new FocusRule.Event(110, RESUME, "game", "MainActivity"),
                new FocusRule.Event(120, PAUSE, "game", "MainActivity"),
                new FocusRule.Event(130, STOP, "game", "MainActivity"));
        check(rule.usedMillis(stoppedWindow, 150) == 45, "stopping a paused window leaves the resumed window active");
        try {
            new FocusRule(100, 200, 100, Set.of("game"));
            throw new AssertionError("threshold at exam start must be rejected");
        } catch (IllegalArgumentException expected) { }
        bedtimeRepeatsAfterAnAlert();
        manualClockChangeRetainsDeliveredThreshold();
        finalSampleMeasuresTheFullWindow();
        System.out.println("Focus rule assertions passed");
    }

    private static void manualClockChangeRetainsDeliveredThreshold() {
        var rule = new FocusRule(100, 400, 60, Set.of("game"));
        var tracker = new FocusRule.Tracker(rule);
        var initial = List.of(event(100, RESUME, "game"), event(160, PAUSE, "game"));
        check(tracker.measure(initial, 175), "first interval is reported");
        tracker.target = 120;

        var rebuilt = tracker.replay();
        check(!rebuilt.measure(initial, 200), "replaying history after a clock change must not repeat the first alert");
        check(rebuilt.measure(List.of(event(200, RESUME, "game")), 260), "another interval still triggers the next alert");
    }

    private static void finalSampleMeasuresTheFullWindow() {
        var manual = new FocusRule.Tracker(new FocusRule(100, 200, 60, Set.of("game")));
        check(!manual.measure(List.of(event(140, RESUME, "game")), 199), "manual threshold not yet reached");
        check(!manual.finalSample(199), "the preceding manual result must leave the session running");
        check(manual.measure(List.of(), 250), "the final manual sample includes the last millisecond");
        check(manual.finalSample(250), "manual mode can finish after its final result");
        check(manual.meter.usedMillis() == 60, "usage after the deadline does not contribute");

        var study = new FocusRule.Tracker(FocusRule.study(100, 60_102, Set.of("notes"), 1));
        check(!study.measure(List.of(event(101, RESUME, "game")), 60_101), "study threshold not yet reached");
        check(!study.finalSample(60_101), "the preceding study result must leave the session running");
        check(study.measure(List.of(), 70_000), "the final study sample reaches the threshold at the deadline");
        check(study.finalSample(70_000), "study mode can finish after its final result");
        check(study.meter.usedMillis() == 60_001, "the study sample also stops at the deadline");
    }

    private static void bedtimeRepeatsAfterAnAlert() {
        var rule = FocusRule.bedtime(100, 400_000, 1);
        var meter = rule.meter();
        meter.advance(List.of(event(100, SCREEN_ON, null)), 60_100);
        check(meter.usedMillis() == rule.threshold(), "first bedtime interval");
        meter.bedtimeAlertDelivered();
        meter.advance(List.of(), 120_099);
        check(meter.usedMillis() < rule.threshold(), "dismissal does not immediately count as a fresh interval");
        meter.advance(List.of(), 120_100);
        check(meter.usedMillis() == rule.threshold(), "continued use reaches the threshold again");
        meter.bedtimeAlertDelivered();
        var breakInUse = List.of(event(149_100, SCREEN_OFF, null), event(190_000, SCREEN_ON, null));
        meter.advance(breakInUse, 249_999);
        check(meter.usedMillis() < rule.threshold(), "screen off separates use intervals");
        meter.advance(List.of(), 250_000);
        check(meter.usedMillis() == rule.threshold(), "another unlock can trigger a fresh reminder");
        var restored = FocusRule.bedtime(250_000, 400_000, 1).meter();
        restored.advance(breakInUse, 309_999);
        check(restored.usedMillis() < rule.threshold(), "restart counts only time since the last delivery");
        restored.advance(List.of(), 310_000);
        check(restored.usedMillis() == rule.threshold(), "restart preserves the next threshold");
    }

    private static void check(boolean ok, String name) {
        if (!ok) throw new AssertionError(name);
    }
}
