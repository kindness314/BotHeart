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
    private int runningJobId = -1;
    private int runGeneration;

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

    static void createChannel(NotificationManager manager) {
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "新邮件提醒", NotificationManager.IMPORTANCE_HIGH));
    }

    static boolean notificationsAllowed(Context context) {
        var manager = context.getSystemService(NotificationManager.class);
        createChannel(manager);
        return manager.areNotificationsEnabled() && manager.getNotificationChannel(CHANNEL).getImportance() != NotificationManager.IMPORTANCE_NONE;
    }

    static boolean enable(Context context) {
        if (enabled(context)) return ensurePeriodic(context);
        if (!ensurePeriodic(context)) return false;
        if (!prefs(context).edit().clear().putBoolean(ENABLED, true)
                .putString("generation", UUID.randomUUID().toString()).commit() || !checkNow(context)) {
            disable(context);
            return false;
        }
        return true;
    }

    static void restore(Context context) {
        if (enabled(context)) ensurePeriodic(context);
    }

    private static boolean ensurePeriodic(Context context) {
        var scheduler = context.getSystemService(JobScheduler.class);
        if (scheduler.getPendingJob(PERIODIC) != null) return true;
        var component = new ComponentName(context, MailAlertJob.class);
        var periodic = new JobInfo.Builder(PERIODIC, component).setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(15 * 60_000L).setPersisted(true).build();
        return scheduler.schedule(periodic) == JobScheduler.RESULT_SUCCESS;
    }

    static boolean checkNow(Context context) {
        if (!enabled(context)) return false;
        var scheduler = context.getSystemService(JobScheduler.class);
        var initial = new JobInfo.Builder(INITIAL, new ComponentName(context, MailAlertJob.class))
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).build();
        return scheduler.getPendingJob(INITIAL) != null || scheduler.schedule(initial) == JobScheduler.RESULT_SUCCESS;
    }

    static void deliver(String cursor, String next, boolean newMail, Runnable notify, Consumer<String> save) {
        if (cursor != null && newMail && !next.equals(cursor)) notify.run();
        save.accept(next);
    }

    private void report(String message) {
        prefs(this).edit().putString("result", message).putLong("checked", System.currentTimeMillis()).apply();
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
        runningJobId = params.getJobId();
        int activeRun = ++runGeneration;
        String cursor = prefs(this).getString("cursor", null);
        String generation = prefs(this).getString("generation", "");
        worker = new Thread(() -> {
            var caller = Thread.currentThread();
            try {
                var connection = ChatConnection.load(this);
                if (connection == null) {
                    getMainExecutor().execute(() -> {
                        if (finish(caller, activeRun, params, generation)) disable(this);
                    });
                    return;
                }
                var response = connection.mailAlerts(cursor);
                String next = response.getString("cursor");
                boolean newMail = response.getBoolean("new_mail");
                if (next == null || !next.matches("[\\x21-\\x7E]{1,128}")) throw new IllegalArgumentException("Invalid mail cursor");
                getMainExecutor().execute(() -> {
                    if (!finish(caller, activeRun, params, generation) || !notificationsAllowed(this)) return;
                    try {
                        deliver(cursor, next, newMail, this::announce, position -> {
                            String result = cursor == null ? "已开始监测新邮件" : newMail ? "已提交通知" : "没有新的未读邮件";
                            prefs(this).edit().putString("cursor", position).putString("result", result)
                                    .putLong("checked", System.currentTimeMillis()).apply();
                        });
                    } catch (SecurityException unavailable) {
                        report("系统未允许提交通知");
                    }
                });
            } catch (ChatConnection.Corrupt denied) {
                getMainExecutor().execute(() -> {
                    if (finish(caller, activeRun, params, generation)) disable(this);
                });
            } catch (ChatConnection.Failure denied) {
                getMainExecutor().execute(() -> {
                    if (!finish(caller, activeRun, params, generation)) return;
                    if (denied.code == 401 || denied.code == 403) disable(this);
                    else report("检查失败，服务返回 HTTP " + denied.code);
                });
            } catch (Exception unavailable) {
                getMainExecutor().execute(() -> {
                    if (finish(caller, activeRun, params, generation)) report("检查失败，未取得有效的服务响应");
                });
            }
        }, "mail-alerts");
        worker.start();
        return true;
    }

    private boolean finish(Thread caller, int activeRun, JobParameters params, String generation) {
        if (worker != caller || activeRun != runGeneration) return false;
        worker = null;
        runningJobId = -1;
        jobFinished(params, false);
        return enabled(this) && generation.equals(prefs(this).getString("generation", ""));
    }

    @Override public boolean onStopJob(JobParameters params) {
        if (params != null && runningJobId == params.getJobId() && worker != null) {
            runGeneration++;
            worker.interrupt();
            worker = null;
            runningJobId = -1;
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
