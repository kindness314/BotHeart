package org.botheart.companion;

import static org.junit.Assert.assertEquals;

import android.content.SharedPreferences;
import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.List;
import org.junit.Test;

public final class MailAlertStateTest {
    @Test public void openSettingsObservePreferenceClearAndUnsubscribeWhenClosed() {
        var settings = new Preferences();
        var states = new ArrayList<Boolean>();
        var unsubscribe = MailAlertJob.observeEnabled(settings.prefs, states::add);
        settings.enabled = false;
        // Android reports a null key when the job clears its settings after a 403.
        settings.notifyChange(null);
        assertEquals(List.of(true, false), states);

        settings.enabled = true;
        settings.notifyChange("enabled");
        assertEquals(List.of(true, false, true), states);
        unsubscribe.run();
        settings.notifyChange(null);
        assertEquals(List.of(true, false, true), states);
    }

    @Test public void failedNotificationPreservesPositionForRetry() {
        var positions = new ArrayList<String>();
        org.junit.Assert.assertThrows(SecurityException.class, () ->
                MailAlertJob.deliver("old", "new", true, () -> { throw new SecurityException(); }, positions::add));
        assertEquals(List.of(), positions);
        var events = new ArrayList<String>();
        MailAlertJob.deliver("old", "new", true, () -> events.add("notice"), events::add);
        MailAlertJob.deliver("new", "new", false, () -> events.add("duplicate"), events::add);
        MailAlertJob.deliver(null, "initial", false, () -> events.add("backlog"), events::add);
        assertEquals(List.of("notice", "new", "new", "initial"), events);
    }

    private static final class Preferences {
        boolean enabled = true;
        final List<SharedPreferences.OnSharedPreferenceChangeListener> listeners = new ArrayList<>();
        final SharedPreferences prefs = (SharedPreferences) Proxy.newProxyInstance(
                SharedPreferences.class.getClassLoader(), new Class<?>[] { SharedPreferences.class },
                (proxy, method, args) -> switch (method.getName()) {
                    case "getBoolean" -> "enabled".equals(args[0]) ? enabled : args[1];
                    case "registerOnSharedPreferenceChangeListener" -> listeners.add((SharedPreferences.OnSharedPreferenceChangeListener) args[0]);
                    case "unregisterOnSharedPreferenceChangeListener" -> listeners.remove(args[0]);
                    default -> throw new AssertionError(method.getName());
                });

        void notifyChange(String key) {
            listeners.forEach(listener -> listener.onSharedPreferenceChanged(prefs, key));
        }
    }
}
