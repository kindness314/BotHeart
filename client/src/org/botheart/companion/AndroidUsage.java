package org.botheart.companion;

import android.app.AppOpsManager;
import android.app.usage.UsageEvents;
import android.app.usage.UsageStatsManager;
import android.content.Context;
import android.os.Process;
import android.os.UserManager;
import java.util.ArrayList;
import java.util.List;

final class AndroidUsage {
    private final Context context;

    AndroidUsage(Context context) { this.context = context; }

    boolean allowed() {
        if (!context.getSystemService(UserManager.class).isUserUnlocked()) return false;
        return context.getSystemService(AppOpsManager.class).unsafeCheckOpNoThrow(
                AppOpsManager.OPSTR_GET_USAGE_STATS, Process.myUid(), context.getPackageName())
                == AppOpsManager.MODE_ALLOWED;
    }

    List<FocusRule.Event> read(long from, long until, boolean includeActivities) {
        var stream = context.getSystemService(UsageStatsManager.class).queryEvents(from, until);
        if (stream == null) return null;
        var result = new ArrayList<FocusRule.Event>();
        var event = new UsageEvents.Event();
        while (stream.getNextEvent(event)) {
            var kind = switch (event.getEventType()) {
                case UsageEvents.Event.ACTIVITY_RESUMED -> FocusRule.Kind.RESUME;
                case UsageEvents.Event.ACTIVITY_PAUSED -> FocusRule.Kind.PAUSE;
                case UsageEvents.Event.ACTIVITY_STOPPED -> FocusRule.Kind.STOP;
                case UsageEvents.Event.SCREEN_NON_INTERACTIVE -> FocusRule.Kind.SCREEN_OFF;
                case UsageEvents.Event.DEVICE_STARTUP, UsageEvents.Event.DEVICE_SHUTDOWN -> FocusRule.Kind.RESET;
                case UsageEvents.Event.SCREEN_INTERACTIVE -> FocusRule.Kind.SCREEN_ON;
                case UsageEvents.Event.KEYGUARD_SHOWN -> FocusRule.Kind.LOCK;
                case UsageEvents.Event.KEYGUARD_HIDDEN -> FocusRule.Kind.UNLOCK;
                default -> null;
            };
            if (kind == null) continue;
            boolean activity = kind == FocusRule.Kind.RESUME || kind == FocusRule.Kind.PAUSE || kind == FocusRule.Kind.STOP;
            if (activity && (!includeActivities || event.getPackageName() == null)) continue;
            result.add(new FocusRule.Event(event.getTimeStamp(), kind,
                    activity ? event.getPackageName() : null, activity ? event.getClassName() : null));
        }
        return result;
    }
}
