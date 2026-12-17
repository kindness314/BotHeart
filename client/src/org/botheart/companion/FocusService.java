package org.botheart.companion;

import android.Manifest;
import android.app.AlarmManager;
import android.app.AlertDialog;
import android.app.KeyguardManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.os.UserManager;
import android.provider.Settings;
import android.view.WindowManager;
import java.text.DateFormat;
import java.time.ZoneId;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.Executors;
import org.botheart.companion.FocusRule.Tracker;

public final class FocusService extends Service {
    static final String MONITOR = "focus_monitor";
    static final String ALERT = "focus_alert";
    private static final String START = "start_focus";
    private static final String STOP_MANUAL = "stop_focus", STOP_STUDY = "stop_study",
            STOP_BEDTIME = "stop_bedtime", STOP_KEEP_ALIVE = "stop_keep_alive";
    private static final String ACK_BEDTIME = "ack_bedtime";
    static final String CONFIRM_BEDTIME_IDLE = "confirm_bedtime_idle";
    static final String ACTION_CONFIRM_BEDTIME_IDLE = "org.botheart.companion.ACTION_CONFIRM_BEDTIME_IDLE";
    static final String ACTION_REVIVE = "org.botheart.companion.ACTION_REVIVE_KEEP_ALIVE";
    private static final int IDLE_CONFIRM_REQ = 741;
    private static final int REVIVE_REQ = 742;
    private static final String BEDTIME_TITLE = "该休息了";
    private static final long BEDTIME_REPEAT_MILLIS = 60_000L;
    static final int RUNNING_ID = 1;
    private static final int ALERT_ID = 2, STUDY_ALERT_ID = 3, BEDTIME_ALERT_ID = 4;
    private static final int MANUAL = 1, STUDY = 2, BEDTIME = 4, KEEP_ALIVE = 8;
    private static final long POLL_MILLIS = 10_000, USAGE_EVENT_DELAY = 2_000;
    // These flags belong to the app main thread and exist only until Android delivers onStartCommand.
    private static boolean manualQueued, studyQueued, bedtimeQueued, keepAliveQueued;
    private static FocusService live;

    private final Handler main = new Handler(Looper.getMainLooper());
    private final java.util.concurrent.ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Runnable pollAgain = this::poll;
    private final Runnable repeatBedtime = this::repeatBedtimeAlert;
    private final Runnable confirmBedtimeIdle = () -> reportBedtimePresence(System.currentTimeMillis(), true);
    private final BroadcastReceiver clockChanges = new BroadcastReceiver() {
        @Override public void onReceive(Context context, Intent intent) {
            String action = intent.getAction();
            long now = System.currentTimeMillis();
            if (Intent.ACTION_SCREEN_OFF.equals(action)) {
                clearBedtimeAlert();
                bedtimeResetAt = now;
                if (screenOffSinceMs == 0L) {
                    screenOffSinceMs = now;
                    store.setBedtimeScreenOffSince(now);
                }
                bedtime = null;
                dismissPopup();
                reportBedtimePresence(now, true);
                scheduleIdleConfirmation(now);
            } else if (Intent.ACTION_SCREEN_ON.equals(action) || Intent.ACTION_USER_PRESENT.equals(action)) {
                if (isPhoneActivelyUsed()) {
                    screenOffSinceMs = 0L;
                    store.setBedtimeScreenOffSince(0L);
                    cancelIdleConfirmation();
                    reportBedtimePresence(now, true);
                }
            } else if (Intent.ACTION_TIME_CHANGED.equals(action)) {
                if (manual != null) manual = manual.replay();
                if (study != null && now < study.rule.end()) study = studyTracker(now);
                clearBedtimeAlert();
                bedtimeResetAt = now;
                bedtime = null;
            }
            poll();
        }
    };
    private FocusStore store;
    private AndroidUsage usage;
    private Tracker manual, study, bedtime;
    private BedtimeWindow bedtimeWindow;
    private String pendingBedtimeText;
    private String pendingBedtimeId;
    private long bedtimeResetAt;
    private long screenOffSinceMs;
    private AlertDialog popup;
    private final List<String> popupMessages = new ArrayList<>(3);
    private int foregroundModes;
    private String studyId;
    private boolean measuring, destroyed, stopping;
    private boolean foregroundRequested;
    private boolean idleAlarmArmed;

    static void channels(Context context) {
        var manager = context.getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(MONITOR, "后台运行状态", NotificationManager.IMPORTANCE_LOW));
        manager.createNotificationChannel(new NotificationChannel(ALERT, "学习与作息提醒", NotificationManager.IMPORTANCE_HIGH));
        MailAlertJob.createChannel(manager);
        ChatReplyReceiver.createChannel(manager);
        for (String retired : new String[]{"bedtime_alert", "study_inbox", "botheart_wake_word"}) {
            if (manager.getNotificationChannel(retired) != null) manager.deleteNotificationChannel(retired);
        }
    }

    static boolean isLive() {
        FocusService cur = live;
        return cur != null && !cur.destroyed && !cur.stopping && cur.foregroundModes != 0;
    }

    /** 供 WakeWordService 复用同一前台通知槽（RUNNING_ID=1），将通知栏两个后台横幅合并为一个。 */
    static Notification buildMergedNotificationForWake() {
        FocusService cur = live;
        if (cur == null || cur.destroyed || cur.stopping || cur.foregroundModes == 0) return null;
        return cur.runningNotification(cur.foregroundModes, true);
    }

    static void refreshSharedNotification() {
        FocusService cur = live;
        if (cur == null || cur.destroyed || cur.stopping) return;
        cur.main.post(() -> {
            if (cur.destroyed || cur.stopping || cur.foregroundModes == 0) return;
            var nm = cur.getSystemService(NotificationManager.class);
            if (nm != null) {
                nm.notify(RUNNING_ID, cur.runningNotification(cur.foregroundModes, WakeWordService.isLive()));
            }
        });
    }

    static boolean notificationsAllowed(Context context) { return notificationsAllowed(context, false); }

    static boolean notificationsAllowed(Context context, boolean bedtime) {
        var manager = context.getSystemService(NotificationManager.class);
        return manager.areNotificationsEnabled() && channelEnabled(manager, MONITOR)
                && channelEnabled(manager, ALERT);
    }

    private static boolean channelEnabled(NotificationManager manager, String id) {
        var channel = manager.getNotificationChannel(id);
        return channel != null && channel.getImportance() != NotificationManager.IMPORTANCE_NONE;
    }

    static boolean ready(Context context, boolean bedtime) {
        channels(context);
        return new AndroidUsage(context).allowed() && notificationsAllowed(context, bedtime);
    }

    private static boolean submit(Context context) {
        try {
            return context.startForegroundService(new Intent(context, FocusService.class).setAction(START)) != null;
        } catch (IllegalStateException | SecurityException rejected) {
            return false;
        }
    }

    static boolean startManual(Context context, long exam, int window, int threshold, Set<String> apps) {
        if (!ready(context, false) || !submit(context)) return false;
        manualQueued = true;
        new FocusStore(context).start(exam, window, threshold, apps);
        return true;
    }

    static void stopManual(Context context) {
        manualQueued = false;
        new FocusStore(context).finish(FocusStore.STOPPED);
        if (live != null) live.poll();
    }

    static boolean startStudy(Context context, String id, String subject, long endsAt, Set<String> exemptions) {
        if (!ready(context, false)) return false;
        var store = new FocusStore(context);
        if (studyQueued || activeStudyId(context) != null) return id.equals(store.studyId());
        boolean restorable = StudyLifecycle.canRestore(store.studyStatus()) && System.currentTimeMillis() < store.studyEnd();
        if (restorable && !id.equals(store.studyId())) return false;
        if (!submit(context)) return false;
        studyQueued = true;
        if (restorable) store.finishStudy(FocusStore.PENDING);
        else store.prepareStudy(id, subject, endsAt, exemptions);
        StudyStopSyncJob.clearPendingIfMatches(context, id);
        MonitorWatchdogJob.update(context);
        StudyInboxJob.syncSchedule(context);
        return true;
    }

    static String activeStudyId(Context context) {
        if (live == null || live.study == null || live.study.rule.end() <= System.currentTimeMillis()) return null;
        var store = new FocusStore(context);
        return FocusStore.ACTIVE.equals(store.studyStatus()) ? live.studyId : null;
    }

    static boolean stopStudy(Context context) {
        return stopStudyInternal(context, true);
    }

    static boolean stopStudyFromRemote(Context context) {
        return stopStudyInternal(context, false);
    }

    private static boolean stopStudyInternal(Context context, boolean syncRemote) {
        var store = new FocusStore(context);
        if (!studyQueued && !StudyLifecycle.canRestore(store.studyStatus())) return false;
        String stoppedId = store.studyId();
        boolean shouldSync = syncRemote && shouldSyncLocalStudyStop(context, store, stoppedId);
        studyQueued = false;
        store.finishStudy(FocusStore.STOPPED);
        if (shouldSync) StudyStopSyncJob.enqueueStop(context, stoppedId);
        if (live != null) live.poll();
        MonitorWatchdogJob.update(context);
        StudyInboxJob.syncSchedule(context);
        return true;
    }

    static boolean shouldSyncLocalStudyStop(Context context, FocusStore store, String studyId) {
        if (studyId == null || studyId.isBlank()) return false;
        if (store.studyAcknowledged()) return true;
        String locallyStarted = context.getApplicationContext()
                .getSharedPreferences("study_panel", Context.MODE_PRIVATE)
                .getString("locally_started", "");
        return studyId.equals(locallyStarted);
    }

    static boolean enableBedtime(Context context) {
        if (!ready(context, true) || !submit(context)) return false;
        bedtimeQueued = true;
        new FocusStore(context).enableBedtime(System.currentTimeMillis());
        MonitorWatchdogJob.update(context);
        return true;
    }

    static void bedtimeSettingsChanged() {
        if (live == null) return;
        live.clearBedtimeAlert();
        live.bedtime = null;
        live.poll();
        live.reportBedtimePresence(System.currentTimeMillis(), true);
    }

    static void bedtimeLinkageChanged(Context context, boolean enabled) {
        var store = new FocusStore(context);
        if (!enabled) {
            BedtimePresenceReporter.reportDisabled(context, store.bedtimeStart(), store.bedtimeEnd());
        } else if (live != null) {
            live.reportBedtimePresence(System.currentTimeMillis(), true);
        }
    }

    static void restoreBedtime(Context context, boolean foreground) {
        if (!context.getSystemService(UserManager.class).isUserUnlocked()) return;
        var store = new FocusStore(context);
        if (!store.bedtimeEnabled() || bedtimeQueued || (live != null && live.hasMode(BEDTIME))) return;
        if (!ready(context, true)) {
            store.bedtimeStatus(FocusStore.PERMISSION);
        } else if (submit(context)) {
            bedtimeQueued = true;
            store.bedtimeStatus(FocusStore.PENDING);
        } else if (foreground) {
            store.bedtimeStatus(FocusStore.INTERRUPTED);
        }
    }

    static void restoreStudy(Context context, boolean foreground) {
        if (!context.getSystemService(UserManager.class).isUserUnlocked()) return;
        var store = new FocusStore(context);
        if (!StudyLifecycle.canRestore(store.studyStatus()) || studyQueued || (live != null && live.study != null)) return;
        if (System.currentTimeMillis() >= store.studyEnd()) {
            markStudyEndedWithSync(context, store);
        } else if (!store.studyAcknowledged()) {
            store.finishStudy(FocusStore.INTERRUPTED);
        } else if (!ready(context, false)) {
            store.finishStudy(FocusStore.PERMISSION);
        } else if (submit(context)) {
            studyQueued = true;
            store.finishStudy(FocusStore.PENDING);
        } else if (foreground) {
            store.finishStudy(FocusStore.INTERRUPTED);
        }
    }

    static void disableBedtime(Context context) {
        bedtimeQueued = false;
        var store = new FocusStore(context);
        store.disableBedtime();
        BedtimePresenceReporter.reportDisabled(context, store.bedtimeStart(), store.bedtimeEnd());
        if (live != null) {
            live.cancelIdleConfirmation();
            live.poll();
        }
        MonitorWatchdogJob.update(context);
    }

    static boolean keepAliveReady(Context context) {
        channels(context);
        var manager = context.getSystemService(NotificationManager.class);
        return manager.areNotificationsEnabled() && channelEnabled(manager, MONITOR);
    }

    static boolean isKeepAliveLive() {
        return live != null && live.hasMode(KEEP_ALIVE);
    }

    static boolean enableKeepAlive(Context context) {
        if (!keepAliveReady(context) || !submit(context)) return false;
        keepAliveQueued = true;
        new FocusStore(context).setKeepAliveEnabled(true);
        MonitorWatchdogJob.update(context);
        return true;
    }

    static void disableKeepAlive(Context context) {
        keepAliveQueued = false;
        new FocusStore(context).setKeepAliveEnabled(false);
        if (live != null) live.poll();
        MonitorWatchdogJob.update(context);
    }

    static void restoreKeepAlive(Context context, boolean foreground) {
        if (!context.getSystemService(UserManager.class).isUserUnlocked()) return;
        var store = new FocusStore(context);
        if (!store.keepAliveEnabled() || keepAliveQueued || (live != null && live.hasMode(KEEP_ALIVE))) return;
        if (!keepAliveReady(context)) {
            store.keepAliveStatus(FocusStore.PERMISSION);
        } else if (submit(context)) {
            keepAliveQueued = true;
            store.keepAliveStatus(FocusStore.PENDING);
        } else if (foreground) {
            store.keepAliveStatus(FocusStore.INTERRUPTED);
        }
    }

    static boolean restoreAll(Context context, boolean foreground) {
        if (!context.getSystemService(UserManager.class).isUserUnlocked()) return true;
        var store = new FocusStore(context);
        boolean wantBedtime = false;
        if (store.bedtimeEnabled() && !bedtimeQueued && (live == null || !live.hasMode(BEDTIME))) {
            if (!ready(context, true)) store.bedtimeStatus(FocusStore.PERMISSION);
            else wantBedtime = true;
        }
        boolean wantStudy = false;
        if (StudyLifecycle.canRestore(store.studyStatus()) && !studyQueued && (live == null || live.study == null)) {
            if (System.currentTimeMillis() >= store.studyEnd()) markStudyEndedWithSync(context, store);
            else if (!store.studyAcknowledged()) store.finishStudy(FocusStore.INTERRUPTED);
            else if (!ready(context, false)) store.finishStudy(FocusStore.PERMISSION);
            else wantStudy = true;
        }
        boolean wantKeepAlive = false;
        if (store.keepAliveEnabled() && !keepAliveQueued && (live == null || !live.hasMode(KEEP_ALIVE))) {
            if (!keepAliveReady(context)) store.keepAliveStatus(FocusStore.PERMISSION);
            else wantKeepAlive = true;
        }
        if (!wantBedtime && !wantStudy && !wantKeepAlive) return true;
        if (submit(context)) {
            if (wantBedtime) {
                bedtimeQueued = true;
                store.bedtimeStatus(FocusStore.PENDING);
            }
            if (wantStudy) {
                studyQueued = true;
                store.finishStudy(FocusStore.PENDING);
            }
            if (wantKeepAlive) {
                keepAliveQueued = true;
                store.keepAliveStatus(FocusStore.PENDING);
            }
            return true;
        }
        if (foreground) {
            if (wantBedtime) store.bedtimeStatus(FocusStore.INTERRUPTED);
            if (wantStudy) store.finishStudy(FocusStore.INTERRUPTED);
            if (wantKeepAlive) store.keepAliveStatus(FocusStore.INTERRUPTED);
        }
        return false;
    }

    static boolean confirmBedtimeIdleIfLive() {
        FocusService current = live;
        if (current == null || current.destroyed) return false;
        if (Looper.myLooper() == Looper.getMainLooper()) {
            current.reportBedtimePresence(System.currentTimeMillis(), true);
        } else {
            current.main.post(() -> {
                if (current.destroyed) return;
                current.reportBedtimePresence(System.currentTimeMillis(), true);
            });
        }
        return true;
    }

    static void reconcile(Context context) {
        var store = new FocusStore(context);
        reconcileInactive(context, store, System.currentTimeMillis());
        if (live != null) live.poll();
        restoreAll(context, true);
        MonitorWatchdogJob.update(context);
    }

    static String recoverySection(FocusStore store, boolean alreadyNotified) {
        return MonitorRecovery.noticeSection(
                store.bedtimeEnabled(), MonitorWatchdogJob.studyInProgress(store), store.keepAliveEnabled(),
                live != null && live.hasMode(BEDTIME), live != null && live.hasMode(STUDY),
                live != null && live.hasMode(KEEP_ALIVE), alreadyNotified);
    }

    private static void markStudyEndedWithSync(Context context, FocusStore store) {
        String endedId = store.studyId();
        boolean shouldSync = shouldSyncLocalStudyStop(context, store, endedId);
        store.finishStudy(FocusStore.ENDED);
        if (shouldSync) StudyStopSyncJob.enqueueStop(context, endedId);
    }

    private static void reconcileInactive(Context context, FocusStore store, long now) {
        if (!manualQueued && (live == null || live.manual == null) && inProgress(store.status())) {
            store.finish(now >= store.exam() ? FocusStore.ENDED : FocusStore.INTERRUPTED);
        }
        if (!studyQueued && (live == null || live.study == null) && StudyLifecycle.canRestore(store.studyStatus())
                && now >= store.studyEnd()) {
            markStudyEndedWithSync(context, store);
        }
    }

    private static boolean inProgress(String status) {
        return FocusStore.PENDING.equals(status) || FocusStore.ACTIVE.equals(status);
    }

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public void onCreate() {
        super.onCreate();
        store = new FocusStore(this);
        usage = new AndroidUsage(this);
        channels(this);
        long persistedOff = store.bedtimeScreenOffSince();
        if (!isPhoneActivelyUsed() && persistedOff > 0L && persistedOff <= System.currentTimeMillis()) {
            screenOffSinceMs = persistedOff;
        } else if (isPhoneActivelyUsed() && persistedOff > 0L) {
            store.setBedtimeScreenOffSince(0L);
        }
        var filter = new IntentFilter(Intent.ACTION_TIME_CHANGED);
        filter.addAction(Intent.ACTION_TIMEZONE_CHANGED);
        filter.addAction(Intent.ACTION_SCREEN_ON);
        filter.addAction(Intent.ACTION_SCREEN_OFF);
        filter.addAction(Intent.ACTION_USER_PRESENT);
        registerReceiver(clockChanges, filter, Context.RECEIVER_NOT_EXPORTED);
    }

    @Override public int onStartCommand(Intent intent, int flags, int id) {
        stopping = false;
        boolean confirmIdle = false;
        if (intent != null) {
            String action = intent.getAction();
            foregroundRequested |= START.equals(action);
            if (STOP_MANUAL.equals(action)) {
                manualQueued = false;
                store.finish(FocusStore.STOPPED);
            } else if (STOP_STUDY.equals(action) && Objects.equals(intent.getIdentifier(), store.studyId())
                    && StudyLifecycle.canRestore(store.studyStatus())) {
                studyQueued = false;
                finishStudy(FocusStore.STOPPED, true);
            } else if (STOP_BEDTIME.equals(action)) {
                bedtimeQueued = false;
                store.disableBedtime();
                cancelIdleConfirmation();
                BedtimePresenceReporter.reportDisabled(this, store.bedtimeStart(), store.bedtimeEnd());
                MonitorWatchdogJob.update(this);
            } else if (STOP_KEEP_ALIVE.equals(action)) {
                keepAliveQueued = false;
                store.setKeepAliveEnabled(false);
                MonitorWatchdogJob.update(this);
            } else if (CONFIRM_BEDTIME_IDLE.equals(action)) {
                confirmIdle = true;
            } else if (ACK_BEDTIME.equals(action) && pendingBedtimeId != null
                    && pendingBedtimeId.equals(intent.getIdentifier())) {
                acknowledgeBedtimeAlert();
            }
        }
        poll();
        if (confirmIdle && !stopping) {
            reportBedtimePresence(System.currentTimeMillis(), true);
        }
        return hasMode(BEDTIME) || hasMode(STUDY) || hasMode(KEEP_ALIVE) ? START_STICKY : START_NOT_STICKY;
    }

    private boolean hasMode(int mode) { return (foregroundModes & mode) != 0; }

    private void configure(long now) {
        reconcileInactive(this, store, now);
        boolean usageReady = usage.allowed();
        var manager = getSystemService(NotificationManager.class);
        boolean notifications = manager.areNotificationsEnabled() && channelEnabled(manager, MONITOR);
        boolean focusReady = usageReady && notifications && channelEnabled(manager, ALERT);
        boolean bedtimeReady = focusReady;

        if (inProgress(store.status())) {
            if ((manual == null || manualQueued) && now >= store.exam()) finishManual(FocusStore.ENDED);
            else if (!focusReady) finishManual(FocusStore.PERMISSION);
            else if (manualQueued) {
                try { manual = new Tracker(store.rule()); }
                catch (IllegalArgumentException invalid) { finishManual(FocusStore.INTERRUPTED); }
            }
        } else {
            manual = null;
        }
        if (inProgress(store.studyStatus())) {
            if ((study == null || studyQueued) && now >= store.studyEnd()) finishStudy(FocusStore.ENDED);
            else if (study == null && !studyQueued && !store.studyAcknowledged()) finishStudy(FocusStore.INTERRUPTED);
            else if (!focusReady) finishStudy(FocusStore.PERMISSION);
            else if (studyQueued || study == null) {
                study = studyTracker(now);
                studyId = store.studyId();
            }
        } else {
            study = null;
            studyId = null;
        }
        boolean bedtimeEnabled = store.bedtimeEnabled();
        if (bedtimeEnabled && !bedtimeReady) store.bedtimeStatus(FocusStore.PERMISSION);
        boolean keepAliveEnabled = store.keepAliveEnabled();
        boolean keepAliveReady = notifications;
        if (keepAliveEnabled && !keepAliveReady) store.keepAliveStatus(FocusStore.PERMISSION);

        int modes = (manual == null ? 0 : MANUAL)
                | (study == null ? 0 : STUDY)
                | (bedtimeEnabled && bedtimeReady ? BEDTIME : 0)
                | (keepAliveEnabled && keepAliveReady ? KEEP_ALIVE : 0);
        boolean studyChanged = studyQueued && study != null;
        manualQueued = studyQueued = bedtimeQueued = keepAliveQueued = false;
        if (modes == 0) {
            shutdown();
            return;
        }
        if (foregroundRequested || modes != foregroundModes || studyChanged) {
            try {
                startForeground(RUNNING_ID, runningNotification(modes), ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
            } catch (IllegalStateException | SecurityException rejected) {
                if (manual != null) finishManual(FocusStore.INTERRUPTED);
                if (study != null && FocusStore.PENDING.equals(store.studyStatus())) finishStudy(FocusStore.INTERRUPTED);
                if (hasMode(BEDTIME) || (modes & BEDTIME) != 0) store.bedtimeStatus(FocusStore.INTERRUPTED);
                if (hasMode(KEEP_ALIVE) || (modes & KEEP_ALIVE) != 0) store.keepAliveStatus(FocusStore.INTERRUPTED);
                shutdown();
                return;
            }
            foregroundModes = modes;
        }
        foregroundRequested = false;
        live = this;
        if (manual != null && FocusStore.PENDING.equals(store.status())) store.finish(FocusStore.ACTIVE);
        if (study != null && FocusStore.PENDING.equals(store.studyStatus())) store.finishStudy(FocusStore.ACTIVE);
        if (hasMode(KEEP_ALIVE)) store.keepAliveStatus(FocusStore.ACTIVE);
        if (hasMode(BEDTIME)) {
            var period = store.bedtimeWindow(now);
            String status = now < period.start() ? FocusStore.WAITING : FocusStore.ACTIVE;
            if (!status.equals(store.bedtimeStatus())) store.bedtimeStatus(status);
        }
        MonitorWatchdogJob.clearNotice(this, store);
    }

    private Tracker studyTracker(long now) {
        var rule = store.studyRule(now);
        return new Tracker(rule, store.studyUsed(), rule.studyTarget(store.studyAlerts()));
    }

    private Notification runningNotification(int modes) {
        return runningNotification(modes, WakeWordService.isLive());
    }

    private Notification runningNotification(int modes, boolean wakeActive) {
        var labels = new ArrayList<String>(5);
        if ((modes & STUDY) != 0) labels.add("复习监测至 " + formatDate(store.studyEnd()));
        if ((modes & BEDTIME) != 0) labels.add("睡前提醒已开启");
        if ((modes & MANUAL) != 0) labels.add("考前提醒至 " + formatDate(store.exam()));
        if ((modes & KEEP_ALIVE) != 0) labels.add("后台守护已开启");
        if (wakeActive) labels.add("语音唤醒「" + WakeWordService.WAKE_WORD_LABEL + "」");
        String text = String.join(" · ", labels);
        String title = modes == KEEP_ALIVE ? "BotHeart 后台守护运行中" : "BotHeart 正在本机监测";
        var notice = notification(MONITOR, title, text, modes == KEEP_ALIVE ? "settings" : "").setOngoing(true)
                .setStyle(new Notification.BigTextStyle().bigText(text));
        if ((modes & STUDY) != 0) notice.addAction(stopAction(STOP_STUDY, "停止复习"));
        if ((modes & BEDTIME) != 0) notice.addAction(stopAction(STOP_BEDTIME, "关闭睡前提醒"));
        if ((modes & MANUAL) != 0) notice.addAction(stopAction(STOP_MANUAL, "停止考前模式"));
        if ((modes & KEEP_ALIVE) != 0 && modes == KEEP_ALIVE) notice.addAction(stopAction(STOP_KEEP_ALIVE, "关闭后台守护"));
        return notice.build();
    }

    private Notification.Action stopAction(String action, String label) {
        var command = new Intent(this, FocusService.class).setAction(action);
        if (STOP_STUDY.equals(action)) command.setIdentifier(studyId);
        var stop = PendingIntent.getService(this, 0, command, PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Action.Builder(null, label, stop)
                .setAuthenticationRequired(true)
                .build();
    }

    private static String formatDate(long millis) {
        return DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT).format(new Date(millis));
    }

    private Notification.Builder notification(String channel, String title, String text, String section) {
        return notification(this, channel, title, text, section);
    }

    private static Notification.Builder notification(Context context, String channel, String title, String text, String section) {
        var settings = new Intent(context, ComposeActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP)
                .putExtra(ComposeActivity.SECTION_EXTRA, section);
        var open = PendingIntent.getActivity(context, section.hashCode(), settings, PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(context, channel).setSmallIcon(R.drawable.heartbeat).setContentTitle(title)
                .setContentText(text).setContentIntent(open);
    }

    private void poll() {
        if (destroyed || stopping) return;
        main.removeCallbacks(pollAgain);
        long now = System.currentTimeMillis();
        configure(now);
        if (pendingBedtimeId != null && !canRepeatBedtime(now)) clearBedtimeAlert();
        if (stopping || measuring) return;

        long next = now + 60_000;
        var samples = new ArrayList<Tracker>(3);
        if (manual != null) {
            if (now >= manual.rule.start()) samples.add(manual);
            next = Math.min(next, now < manual.rule.start() ? manual.rule.start() : manual.rule.end() + USAGE_EVENT_DELAY);
        }
        if (study != null) {
            samples.add(study);
            next = Math.min(next, study.rule.end() + USAGE_EVENT_DELAY);
        }
        BedtimeWindow previousWindow = bedtimeWindow;
        bedtimeWindow = hasMode(BEDTIME) ? store.bedtimeWindow(now) : null;
        if (bedtimeWindow != null && now >= bedtimeWindow.start()) {
            long start = Math.max(bedtimeWindow.start(), store.bedtimeSince());
            start = Math.max(start, bedtimeResetAt);
            long lastAlert = store.bedtimeAlertAt();
            if (lastAlert <= now) start = Math.max(start, lastAlert);
            if (start < bedtimeWindow.end()) {
                if (bedtime == null || !bedtimeWindow.equals(previousWindow)) {
                    bedtime = new Tracker(FocusRule.bedtime(start, bedtimeWindow.end(), store.bedtimeMinutes()));
                }
                samples.add(bedtime);
            }
        } else {
            bedtime = null;
        }
        if (bedtimeWindow != null) {
            next = Math.min(next, now < bedtimeWindow.start() ? bedtimeWindow.start() : bedtimeWindow.end());
            reportBedtimePresence(now, false);
        }
        if (samples.isEmpty()) {
            main.postDelayed(pollAgain, Math.max(1, next - now));
        } else {
            long delay = Math.max(1, Math.min(POLL_MILLIS, next - now));
            measuring = true;
            worker.execute(() -> measure(samples, now - USAGE_EVENT_DELAY, delay));
        }
    }

    private void measure(List<Tracker> samples, long until, long delay) {
        var reached = new ArrayList<Tracker>(samples.size());
        boolean denied = false;
        try {
            long from = until;
            long through = Long.MIN_VALUE;
            boolean includeActivities = false;
            for (Tracker sample : samples) {
                from = Math.min(from, sample.next);
                through = Math.max(through, Math.min(until, sample.rule.end()));
                includeActivities |= sample.rule.mode() != FocusRule.Mode.BEDTIME;
            }
            var events = from < through ? usage.read(from, through, includeActivities) : null;
            if (events != null) {
                for (Tracker sample : samples) {
                    if (sample.measure(events, until)) reached.add(sample);
                }
            }
        } catch (SecurityException revoked) {
            denied = true;
        }
        boolean permissionDenied = denied;
        main.post(() -> checked(samples, reached, permissionDenied, until, delay));
    }

    private void checked(List<Tracker> samples, List<Tracker> reached, boolean permissionDenied, long until, long delay) {
        measuring = false;
        if (destroyed || stopping) return;
        long now = System.currentTimeMillis();
        if (permissionDenied) {
            if (manual != null) finishManual(FocusStore.PERMISSION);
            if (study != null) finishStudy(FocusStore.PERMISSION);
            if (hasMode(BEDTIME)) store.bedtimeStatus(FocusStore.PERMISSION);
            shutdown();
            return;
        }
        configure(now);
        if (stopping) return;
        if (study != null && samples.contains(study) && study.meter.usedMillis() > store.studyUsed()) {
            store.studyUsed(study.meter.usedMillis());
        }
        for (Tracker sample : reached) {
            if (sample == manual) {
                long interval = sample.rule.threshold();
                long crossed = sample.meter.usedMillis() / interval * interval;
                if (postAlert(ALERT_ID, ALERT, "离开娱乐应用，准备考试",
                        "所选应用已累计使用 " + crossed / 60_000L + " 分钟。", "manual")) {
                    sample.target = crossed + interval;
                }
            } else if (sample == study && store.studyAcknowledged()) {
                int count = store.studyAlerts() + 1;
                long minutes = sample.rule.studyTarget(count - 1) / 60_000L;
                if (postAlert(STUDY_ALERT_ID, ALERT, "回到复习", "未允许的应用累计使用已超过 " + minutes + " 分钟。", "study")) {
                    store.studyAlert(count);
                    sample.target = sample.rule.studyTarget(count);
                }
            } else if (sample == bedtime && hasMode(BEDTIME) && bedtimeWindow != null
                    && now >= bedtimeWindow.start() && now < bedtimeWindow.end()
                    && bedtimeWindow.equals(store.bedtimeWindow(now))) {
                if (pendingBedtimeId == null && canRepeatBedtime(now)) {
                    long minutes = sample.rule.threshold() / 60_000L;
                    pendingBedtimeText = "睡前已连续使用手机 " + minutes + " 分钟。";
                    pendingBedtimeId = java.util.UUID.randomUUID().toString();
                    if (showBedtimeAlert()) {
                        store.bedtimeAlert(sample.next);
                        sample.meter.bedtimeAlertDelivered();
                        main.postDelayed(repeatBedtime, BEDTIME_REPEAT_MILLIS);
                    } else {
                        clearBedtimeAlert();
                    }
                }
            }
        }
        // Keep the trackers alive until a result covers their deadline, including the event delivery delay.
        if (manual != null && samples.contains(manual) && manual.finalSample(until)) finishManual(FocusStore.ENDED);
        if (study != null && samples.contains(study) && study.finalSample(until)) finishStudy(FocusStore.ENDED);
        configure(now);
        if (!stopping) main.postDelayed(pollAgain, delay);
    }

    private boolean isPhoneActivelyUsed() {
        var power = getSystemService(PowerManager.class);
        var keyguard = getSystemService(KeyguardManager.class);
        return power != null && power.isInteractive() && (keyguard == null || !keyguard.isKeyguardLocked());
    }

    private PendingIntent idleConfirmIntent() {
        var intent = new Intent(this, BedtimeBootReceiver.class).setAction(ACTION_CONFIRM_BEDTIME_IDLE);
        return PendingIntent.getBroadcast(this, IDLE_CONFIRM_REQ, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private static void scheduleWakeupAlarm(AlarmManager alarms, long triggerAtElapsed, PendingIntent pending) {
        if (alarms.canScheduleExactAlarms()) {
            try {
                alarms.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAtElapsed, pending);
                return;
            } catch (SecurityException ignored) {
                // Fall back to inexact idle-allowed alarm if exact permission was revoked mid-flight.
            }
        }
        alarms.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAtElapsed, pending);
    }

    private void cancelIdleConfirmation() {
        idleAlarmArmed = false;
        main.removeCallbacks(confirmBedtimeIdle);
        var alarms = getSystemService(AlarmManager.class);
        if (alarms != null) alarms.cancel(idleConfirmIntent());
    }

    private void scheduleIdleConfirmation(long now) {
        cancelIdleConfirmation();
        if (store == null || !hasMode(BEDTIME) || !store.bedtimeQqLinkage()) return;
        BedtimeWindow window = bedtimeWindow != null ? bedtimeWindow : store.bedtimeWindow(now);
        long idleReadyMs = (screenOffSinceMs > 0L ? screenOffSinceMs : now)
                + BedtimePresenceReporter.SUPPRESS_AFTER_SEC * 1000L + 5_000L;
        long windowReportStartMs = window.start() - BedtimePresenceReporter.PRE_WINDOW_GRACE_MS;
        long targetMs;
        if (BedtimePresenceReporter.inReportingWindow(window, now)) {
            targetMs = idleReadyMs;
        } else if (now < windowReportStartMs && (windowReportStartMs - now) <= 4L * 3600L * 1000L) {
            // 提前息屏入睡时也必须预约 Doze 穿透闹钟，防止深度休眠冻结上报导致整晚误发 QQ 催睡（R10-04）
            targetMs = Math.max(windowReportStartMs + 5_000L, idleReadyMs);
        } else {
            return;
        }
        long delayMs = Math.max(5_000L, targetMs - now);
        idleAlarmArmed = true;
        main.postDelayed(confirmBedtimeIdle, delayMs);
        var alarms = getSystemService(AlarmManager.class);
        if (alarms != null) {
            scheduleWakeupAlarm(alarms, SystemClock.elapsedRealtime() + delayMs, idleConfirmIntent());
        }
    }

    private void reportBedtimePresence(long now, boolean force) {
        if (destroyed || store == null || !hasMode(BEDTIME)) return;
        BedtimeWindow window = bedtimeWindow != null ? bedtimeWindow : store.bedtimeWindow(now);
        if (!BedtimePresenceReporter.inReportingWindow(window, now)) return;
        boolean linkageEnabled = store.bedtimeQqLinkage();
        if (!linkageEnabled) return;
        boolean inUse = isPhoneActivelyUsed();
        if (inUse) {
            if (screenOffSinceMs != 0L) store.setBedtimeScreenOffSince(0L);
            screenOffSinceMs = 0L;
        } else if (screenOffSinceMs == 0L) {
            long persisted = store.bedtimeScreenOffSince();
            screenOffSinceMs = (persisted > 0L && persisted <= now) ? persisted : (bedtimeResetAt > 0L ? bedtimeResetAt : now);
            store.setBedtimeScreenOffSince(screenOffSinceMs);
        }
        if (!inUse && !idleAlarmArmed
                && (now - screenOffSinceMs) < BedtimePresenceReporter.SUPPRESS_AFTER_SEC * 1000L) {
            scheduleIdleConfirmation(now);
        }
        BedtimePresenceReporter.reportIfNeeded(
                this,
                true,
                inUse,
                screenOffSinceMs,
                store.bedtimeStart(),
                store.bedtimeEnd(),
                force
        );
    }

    private boolean canRepeatBedtime(long now) {
        return hasMode(BEDTIME) && store.bedtimeEnabled() && bedtimeWindow != null
                && now >= bedtimeWindow.start() && now < bedtimeWindow.end()
                && getSystemService(PowerManager.class).isInteractive()
                && !getSystemService(KeyguardManager.class).isKeyguardLocked();
    }

    private void repeatBedtimeAlert() {
        if (pendingBedtimeId == null) return;
        if (!canRepeatBedtime(System.currentTimeMillis())) {
            clearBedtimeAlert();
            return;
        }
        showBedtimeAlert();
        main.postDelayed(repeatBedtime, BEDTIME_REPEAT_MILLIS);
    }

    private boolean showBedtimeAlert() {
        boolean shown = showPopup(BEDTIME_TITLE, pendingBedtimeText);
        var command = new Intent(this, FocusService.class).setAction(ACK_BEDTIME).setIdentifier(pendingBedtimeId);
        var acknowledge = PendingIntent.getService(this, 0, command, PendingIntent.FLAG_IMMUTABLE);
        var notice = notification(ALERT, BEDTIME_TITLE, pendingBedtimeText, "bedtime")
                .setDeleteIntent(acknowledge).addAction(new Notification.Action.Builder(null, "知道了", acknowledge).build());
        return postAlert(this, BEDTIME_ALERT_ID, ALERT, notice) || shown;
    }

    private void acknowledgeBedtimeAlert() {
        clearBedtimeAlert();
        store.bedtimeAlert(System.currentTimeMillis());
        bedtime = null;
    }

    private void clearBedtimeAlert() {
        if (pendingBedtimeId == null) return;
        main.removeCallbacks(repeatBedtime);
        popupMessages.remove(BEDTIME_TITLE + "\n" + pendingBedtimeText);
        pendingBedtimeText = pendingBedtimeId = null;
        getSystemService(NotificationManager.class).cancel(BEDTIME_ALERT_ID);
        if (popup != null) {
            if (popupMessages.isEmpty()) dismissPopup();
            else popup.setMessage(String.join("\n\n", popupMessages));
        }
    }

    private boolean postAlert(int id, String channel, String title, String text, String section) {
        boolean shown = showPopup(title, text);
        return postAlert(this, id, channel, title, text, section) || shown;
    }

    private boolean showPopup(String title, String text) {
        if (!Settings.canDrawOverlays(this) || !getSystemService(PowerManager.class).isInteractive()
                || getSystemService(KeyguardManager.class).isKeyguardLocked()) return false;
        String message = title + "\n" + text;
        if (!popupMessages.contains(message)) popupMessages.add(message);
        String details = String.join("\n\n", popupMessages);
        if (popup != null) {
            popup.setMessage(details);
            return true;
        }
        var dialog = new AlertDialog.Builder(this, android.R.style.Theme_Material_Light_Dialog_Alert)
                .setTitle("BotHeart 用机提醒").setMessage(details).setPositiveButton("知道了", null).create();
        dialog.getWindow().setType(WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY);
        dialog.setCanceledOnTouchOutside(false);
        dialog.setOnDismissListener(closed -> {
            if (popup == dialog) {
                popup = null;
                popupMessages.clear();
                if (pendingBedtimeId != null) acknowledgeBedtimeAlert();
            }
        });
        try {
            dialog.show();
            popup = dialog;
            return true;
        } catch (WindowManager.BadTokenException | SecurityException unavailable) {
            popupMessages.clear();
            return false;
        }
    }

    private void dismissPopup() {
        if (popup == null) return;
        popup.dismiss();
        popup = null;
        popupMessages.clear();
    }

    static boolean postRecoveryNotice(Context context, int id, String section) {
        return postAlert(context, id, ALERT, "监测已中断，点此恢复", "打开 BotHeart 以恢复本机监测。", section);
    }

    private static boolean postAlert(Context context, int id, String channel, String title, String text, String section) {
        return postAlert(context, id, channel, notification(context, channel, title, text, section).setAutoCancel(true));
    }

    private static boolean postAlert(Context context, int id, String channel, Notification.Builder notice) {
        if (context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) return false;
        var manager = context.getSystemService(NotificationManager.class);
        if (!channelEnabled(manager, channel)) return false;
        try {
            manager.notify(id, notice.build());
            return true;
        } catch (SecurityException revoked) {
            return false;
        }
    }

    private void finishManual(String status) {
        manual = null;
        store.finish(status);
    }

    private void finishStudy(String status) {
        finishStudy(status, FocusStore.ENDED.equals(status));
    }

    private void finishStudy(String status, boolean syncRemoteStop) {
        String finishedId = studyId != null ? studyId : store.studyId();
        boolean shouldSync = syncRemoteStop && shouldSyncLocalStudyStop(this, store, finishedId);
        study = null;
        studyId = null;
        store.finishStudy(status);
        if (shouldSync) StudyStopSyncJob.enqueueStop(this, finishedId);
        if (FocusStore.ENDED.equals(status) || FocusStore.STOPPED.equals(status)) {
            MonitorWatchdogJob.update(this);
            StudyInboxJob.syncSchedule(this);
        }
    }

    private void shutdown() {
        stopping = true;
        if (foregroundRequested && foregroundModes == 0) {
            // Android requires promotion even when a queued request was canceled before delivery.
            try {
                var notice = notification(MONITOR, "BotHeart 本机监测", "本次监测已结束", "").build();
                startForeground(RUNNING_ID, notice, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
            } catch (IllegalStateException | SecurityException rejected) {
                // A platform rejection can prevent promotion. Clear the request and stop this service.
            }
        }
        foregroundRequested = false;
        if (live == this) live = null;
        foregroundModes = 0;
        if (WakeWordService.isLive()) {
            // 语音唤醒仍在线时保留共享通知槽，交给 WakeWordService 刷新为单独唤醒横幅
            stopForeground(STOP_FOREGROUND_DETACH);
            WakeWordService.refreshStandaloneNotification(this);
        } else {
            stopForeground(STOP_FOREGROUND_REMOVE);
        }
        stopSelf();
    }

    @Override public void onTaskRemoved(Intent rootIntent) {
        // 用户从最近任务划掉页面后，若后台守护/睡前/学习监测已开启，通过 AlarmManager 1.5s 后无页面自动复活
        if (store != null && (store.keepAliveEnabled() || store.bedtimeEnabled() || MonitorWatchdogJob.studyInProgress(store))) {
            scheduleHeadlessRevive(this);
            MonitorWatchdogJob.update(this);
        }
        super.onTaskRemoved(rootIntent);
    }

    static void scheduleHeadlessRevive(Context context) {
        var alarms = context.getSystemService(AlarmManager.class);
        if (alarms == null) return;
        var revive = new Intent(context, BedtimeBootReceiver.class).setAction(ACTION_REVIVE);
        var pending = PendingIntent.getBroadcast(
                context,
                REVIVE_REQ,
                revive,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );
        scheduleWakeupAlarm(alarms, SystemClock.elapsedRealtime() + 1_500L, pending);
    }

    @Override public void onDestroy() {
        destroyed = true;
        if (store == null || !store.bedtimeEnabled() || !store.bedtimeQqLinkage()) {
            cancelIdleConfirmation();
        } else {
            idleAlarmArmed = false;
            main.removeCallbacks(confirmBedtimeIdle);
        }
        clearBedtimeAlert();
        dismissPopup();
        if (live == this) {
            live = null;
            if (manual != null && inProgress(store.status())) finishManual(FocusStore.INTERRUPTED);
            if (hasMode(BEDTIME) && store.bedtimeEnabled()) store.bedtimeStatus(FocusStore.INTERRUPTED);
            if (hasMode(KEEP_ALIVE) && store.keepAliveEnabled()) store.keepAliveStatus(FocusStore.INTERRUPTED);
        }
        unregisterReceiver(clockChanges);
        main.removeCallbacksAndMessages(null);
        worker.shutdownNow();
        super.onDestroy();
    }
}
