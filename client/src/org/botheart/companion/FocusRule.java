package org.botheart.companion;

import java.util.HashMap;
import java.util.List;
import java.util.Set;

/** Measures ordered Android usage events within a single local monitoring window. */
record FocusRule(long start, long end, long threshold, Set<String> apps, Mode mode) {
    static final long FIVE_MINUTES = 300_000L;
    static final int DEFAULT_STUDY_MINUTES = 3;
    static final int DEFAULT_BEDTIME_MINUTES = 5;

    long studyTarget(int alerts) { return (alerts + 1L) * (threshold - 1) + 1; }

    static boolean validManualWindow(int window, int threshold) {
        return window >= 2 && window <= 1440 && threshold >= 1 && threshold < window;
    }

    FocusRule(long start, long end, long threshold, Set<String> apps) {
        this(start, end, threshold, apps, Mode.MANUAL);
    }

    FocusRule {
        apps = Set.copyOf(apps);
        if (start >= end || threshold <= 0
                || (mode == Mode.MANUAL && (threshold >= end - start || apps.isEmpty()))) {
            throw new IllegalArgumentException("Invalid focus window");
        }
    }

    static FocusRule study(long start, long end, Set<String> exemptions) {
        return study(start, end, exemptions, DEFAULT_STUDY_MINUTES);
    }

    static FocusRule study(long start, long end, Set<String> exemptions, int minutes) {
        return new FocusRule(start, end, minutes * 60_000L + 1, exemptions, Mode.STUDY);
    }

    static FocusRule bedtime(long start, long end) {
        return bedtime(start, end, DEFAULT_BEDTIME_MINUTES);
    }

    static FocusRule bedtime(long start, long end, int minutes) {
        return new FocusRule(start, end, minutes * 60_000L, Set.of(), Mode.BEDTIME);
    }

    enum Mode { MANUAL, STUDY, BEDTIME }
    enum Kind { RESUME, PAUSE, STOP, SCREEN_OFF, SCREEN_ON, LOCK, UNLOCK, RESET }
    record Event(long at, Kind kind, String app, String activity) {}

    long usedMillis(List<Event> events, long now) {
        var meter = meter();
        meter.advance(events, now);
        return meter.usedMillis();
    }

    Meter meter() { return meter(0); }

    Meter meter(long priorUsage) { return new Meter(priorUsage); }

    static final class Tracker {
        final FocusRule rule;
        final Meter meter;
        long next;
        long target;

        Tracker(FocusRule rule) {
            this(rule, 0, rule.threshold());
        }

        Tracker(FocusRule rule, long priorUsage, long target) {
            this.rule = rule;
            meter = rule.meter(priorUsage);
            this.target = target;
            // Earlier screen and activity transitions establish state at the boundary.
            next = Math.max(0, rule.start() - 86_400_000L);
        }

        Tracker replay() { return new Tracker(rule, 0, target); }

        boolean finalSample(long until) { return until >= rule.end(); }

        boolean measure(List<Event> events, long until) {
            until = Math.min(until, rule.end());
            if (until <= rule.start() || until <= next) return false;
            int first = 0;
            while (first < events.size() && events.get(first).at() < next) first++;
            meter.advance(events.subList(first, events.size()), until);
            next = until;
            return meter.usedMillis() >= target;
        }
    }

    final class Meter {
        private record Activity(String app, String name) {}
        private static final class ActivityState {
            int resumed;
            int paused;
        }

        // Android can resume multiple instances of the same class in different windows.
        private final HashMap<Activity, ActivityState> activities = new HashMap<>();
        private int resumedActivities;
        private long cursor = start;
        private long total, continuous, longest;
        private boolean visible = mode != Mode.BEDTIME;
        private boolean locked;

        private Meter(long priorUsage) { total = priorUsage; }

        void advance(List<Event> events, long now) {
            long until = Math.min(now, end);
            for (Event event : events) {
                if (event.at() >= until) break;
                accrue(event.at());
                switch (event.kind()) {
                    case SCREEN_OFF -> screenState(false, locked);
                    case SCREEN_ON -> screenState(true, locked);
                    case LOCK -> screenState(visible, true);
                    case UNLOCK -> screenState(visible, false);
                    case RESET -> {
                        clearActivities();
                        screenState(false, false);
                    }
                    case RESUME, PAUSE, STOP -> activityChanged(event);
                }
            }
            accrue(until);
        }

        private void activityChanged(Event event) {
            if (!counts(event.app())) return;
            var activity = new Activity(event.app(), event.activity());
            if (event.kind() == Kind.RESUME) {
                if (mode != Mode.STUDY && (!visible || locked)) return;
                var state = activities.computeIfAbsent(activity, ignored -> new ActivityState());
                if (state.paused > 0) state.paused--;
                state.resumed++;
                resumedActivities++;
                return;
            }
            var state = activities.get(activity);
            if (state == null) return;
            if (event.kind() == Kind.STOP && state.paused > 0) {
                state.paused--;
            } else if (state.resumed > 0) {
                state.resumed--;
                resumedActivities--;
                if (event.kind() == Kind.PAUSE) state.paused++;
            }
            if (state.paused == 0 && state.resumed == 0) activities.remove(activity);
        }

        private void clearActivities() {
            activities.clear();
            resumedActivities = 0;
        }

        private void screenState(boolean visible, boolean locked) {
            this.visible = visible;
            this.locked = locked;
            if (!visible || locked) {
                continuous = 0;
                if (mode == Mode.MANUAL) clearActivities();
            }
        }

        long usedMillis() { return mode == Mode.BEDTIME ? longest : total; }

        void bedtimeAlertDelivered() {
            continuous = 0;
            longest = 0;
        }

        private boolean counts(String app) {
            return app != null && switch (mode) {
                case MANUAL -> apps.contains(app);
                case STUDY -> !apps.contains(app);
                case BEDTIME -> false;
            };
        }

        private void accrue(long until) {
            if (until <= cursor) return;
            if (visible && !locked) {
                long duration = until - cursor;
                if (mode == Mode.BEDTIME) {
                    continuous += duration;
                    longest = Math.max(longest, continuous);
                } else if (resumedActivities > 0) {
                    total += duration;
                }
            }
            cursor = until;
        }
    }
}
