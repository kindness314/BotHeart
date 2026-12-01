package org.botheart.companion;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;

import java.util.UUID;
import java.util.function.Consumer;

public final class MailAlertJob extends JobService {
    private static final String CHANNEL = "mail_alerts";
    private static final int PERIODIC = 731, INITIAL = 732, NOTICE = 733;
    private static final String ENABLED = "enabled";
    private Thread worker;
    private JobParameters running;

    static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences(CHANNEL, MODE_PRIVATE);
    }

    static boolean enabled(Context context) {
        return prefs(context).getBoolean(ENABLED, false);
    }

    static Runnable observeEnabled(SharedPreferences settings, Consumer<Boolean> observer) {
        SharedPreferences.OnSharedPreferenceChangeListener listener = (prefs, key) -> {
            if (key == null || ENABLED.equals(key)) observer.accept(prefs.getBoolean(ENABLED, false));
        };
        settings.registerOnSharedPreferenceChangeListener(listener);
        observer.accept(settings.getBoolean(ENABLED, false));
        return () -> settings.unregisterOnSharedPreferenceChangeListener(listener);
    }

    static boolean notificationsAllowed(Context context) {
        var manager = context.getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "163 新邮件提醒", NotificationManager.IMPORTANCE_DEFAULT));
        return manager.areNotificationsEnabled() && manager.getNotificationChannel(CHANNEL).getImportance() != NotificationManager.IMPORTANCE_NONE;
    }

    static boolean enable(Context context) {
        if (enabled(context)) return true;
        var scheduler = context.getSystemService(JobScheduler.class);
        var component = new ComponentName(context, MailAlertJob.class);
        var periodic = new JobInfo.Builder(PERIODIC, component).setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(15 * 60_000L).setPersisted(true).build();
        if (scheduler.schedule(periodic) != JobScheduler.RESULT_SUCCESS) return false;
        var initial = new JobInfo.Builder(INITIAL, component).setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).build();
        if (scheduler.schedule(initial) != JobScheduler.RESULT_SUCCESS || !prefs(context).edit().clear()
                .putBoolean(ENABLED, true).putString("generation", UUID.randomUUID().toString()).commit()) {
            disable(context);
            return false;
        }
        return true;
    }

    static void disable(Context context) {
        prefs(context).edit().clear().apply();
        var scheduler = context.getSystemService(JobScheduler.class);
        scheduler.cancel(INITIAL);
        scheduler.cancel(PERIODIC);
        context.getSystemService(NotificationManager.class).cancel(NOTICE);
    }

    @Override public boolean onStartJob(JobParameters params) {
        if (worker != null || !enabled(this) || !notificationsAllowed(this)) return false;
        running = params;
        String cursor = prefs(this).getString("cursor", null);
        String generation = prefs(this).getString("generation", "");
        worker = new Thread(() -> {
            var caller = Thread.currentThread();
            try {
                var connection = ChatConnection.load(this);
                if (connection == null) {
                    getMainExecutor().execute(() -> {
                        if (finish(caller, params, generation)) disable(this);
                    });
                    return;
                }
                var response = connection.mailAlerts(cursor);
                String next = response.getString("cursor");
                boolean newMail = response.getBoolean("new_mail");
                if (next.isEmpty() || next.length() > 128) throw new IllegalArgumentException("Invalid mail cursor");
                getMainExecutor().execute(() -> {
                    if (!finish(caller, params, generation) || !notificationsAllowed(this)) return;
                    if (!prefs(this).edit().putString("cursor", next).commit()) return;
                    if (cursor != null && newMail && !next.equals(cursor)) announce();
                });
            } catch (ChatConnection.Corrupt denied) {
                getMainExecutor().execute(() -> {
                    if (finish(caller, params, generation)) disable(this);
                });
            } catch (ChatConnection.Failure denied) {
                getMainExecutor().execute(() -> {
                    if (finish(caller, params, generation) && (denied.code == 401 || denied.code == 403)) disable(this);
                });
            } catch (Exception unavailable) {
                getMainExecutor().execute(() -> finish(caller, params, generation));
            }
        }, "mail-alerts");
        worker.start();
        return true;
    }

    private boolean finish(Thread caller, JobParameters params, String generation) {
        if (worker != caller) return false;
        worker = null;
        running = null;
        jobFinished(params, false);
        return enabled(this) && generation.equals(prefs(this).getString("generation", ""));
    }

    @Override public boolean onStopJob(JobParameters params) {
        if (running == params && worker != null) {
            worker.interrupt();
            worker = null;
            running = null;
        }
        return false;
    }

    private void announce() {
        var open = new Intent(Intent.ACTION_VIEW, Uri.parse("https://mail.163.com/"));
        var target = PendingIntent.getActivity(this, NOTICE, open, PendingIntent.FLAG_IMMUTABLE);
        var notice = new Notification.Builder(this, CHANNEL).setSmallIcon(R.drawable.heartbeat)
                .setContentTitle("有新邮件").setVisibility(Notification.VISIBILITY_PUBLIC)
                .setContentIntent(target).setAutoCancel(true).build();
        getSystemService(NotificationManager.class).notify(NOTICE, notice);
    }
}
