package org.botheart.companion;

import android.app.Activity;
import android.content.Context;
import java.util.Set;

/** Main-thread controls for a study session. Android usage events remain on-device. */
final class StudyMonitor {
    private StudyMonitor() {}

    /**
     * Called from the foreground UI after the user grants Usage Access and notifications.
     * True means the service request was accepted. Observe {@link FocusStore#STUDY_STATUS_KEY}
     * and wait for {@link #activeId(Context)} before acknowledging the start to a caller.
     */
    static boolean start(Activity activity, String id, String subject, long endsAt, Set<String> exemptions) {
        if (activity.isFinishing() || activity.isDestroyed() || id == null || id.isBlank()
                || endsAt <= System.currentTimeMillis()) return false;
        String label = subject == null || subject.isBlank() ? "复习" : subject.strip();
        return FocusService.startStudy(activity, id, label, endsAt, exemptions);
    }

    /** Exposes a live foreground session. Persisted sessions can be restored by FocusService. */
    static String activeId(Context context) { return FocusService.activeStudyId(context); }

    /** Cancels a locally queued, active, or suspended study window. */
    static boolean stop(Context context) { return FocusService.stopStudy(context); }
}
