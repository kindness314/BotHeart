package org.botheart.companion;

import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.telecom.TelecomManager;
import java.security.SecureRandom;
import java.time.ZoneId;
import java.util.Base64;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;

public final class FocusStore {
    static final String IDLE = "idle", PENDING = "pending", ACTIVE = "active", FIRED = "fired",
            WAITING = "waiting", ENDED = "ended", STOPPED = "stopped", PERMISSION = "permission", INTERRUPTED = "interrupted";
    static final String MANUAL_STATUS_KEY = "status";
    static final String STUDY_STATUS_KEY = "study_status";
    static final String BEDTIME_ALERT_AT_KEY = "bedtime_alert_at";
    static final String KEEP_ALIVE_ENABLED_KEY = "keep_alive_enabled";
    static final String KEEP_ALIVE_STATUS_KEY = "keep_alive_status";
    static final String HIDE_FROM_RECENTS_KEY = "hide_from_recents";
    private static final String BEDTIME_SCREEN_OFF_SINCE_KEY = "bedtime_screen_off_since";
    private static final String AI_EXCEPTIONS = "study_ai_exceptions", OTHER_EXCEPTIONS = "study_other_exceptions";
    private final Context context;
    final SharedPreferences prefs;

    FocusStore(Context context) {
        this.context = context;
        prefs = context.getSharedPreferences("focus", Context.MODE_PRIVATE);
    }

    String status() { return prefs.getString(MANUAL_STATUS_KEY, IDLE); }
    Set<String> apps() { return prefs.getStringSet("apps", Set.of()); }
    long exam() { return prefs.getLong("exam", 0); }
    int window() { return prefs.getInt("window", 45); }
    int threshold() { return prefs.getInt("threshold", 5); }

    void start(long exam, int window, int threshold, Set<String> apps) {
        prefs.edit().putLong("exam", exam).putInt("window", window).putInt("threshold", threshold)
                .putStringSet("apps", Set.copyOf(apps)).putString(MANUAL_STATUS_KEY, PENDING).apply();
    }

    FocusRule rule() {
        return new FocusRule(exam() - window() * 60_000L, exam(), threshold() * 60_000L, apps());
    }

    void finish(String status) { prefs.edit().putString(MANUAL_STATUS_KEY, status).apply(); }

    String studyStatus() { return prefs.getString(STUDY_STATUS_KEY, IDLE); }
    String studyId() { return prefs.getString("study_id", null); }
    String studySubject() { return prefs.getString("study_subject", "复习"); }
    long studyEnd() { return prefs.getLong("study_end", 0); }
    boolean studyAcknowledged() { return prefs.getBoolean("study_acknowledged", true); }
    void confirmStudy(String id) {
        if (id.equals(studyId())) prefs.edit().putBoolean("study_acknowledged", true).apply();
    }
    int studyMinutes() { return prefs.getInt("study_threshold_minutes", FocusRule.DEFAULT_STUDY_MINUTES); }
    void studyMinutes(int minutes) { prefs.edit().putInt("study_threshold_minutes", minutes).apply(); }
    boolean studyAlerted() { return studyAlerts() > 0; }
    int studyAlerts() {
        long oldInterval = FocusRule.DEFAULT_STUDY_MINUTES * 60_000L;
        int coveredIntervals = (int) (legacyStudyAlerts() * FocusRule.FIVE_MINUTES / oldInterval);
        return prefs.getInt("study_interval_alerts", prefs.getInt("study_three_minute_alerts", coveredIntervals));
    }
    private int legacyStudyAlerts() {
        return prefs.getInt("study_alerts", prefs.getBoolean("study_alerted", false) ? 1 : 0);
    }
    long studyUsed() { return prefs.getLong("study_used_ms", legacyStudyAlerts() * FocusRule.FIVE_MINUTES); }
    void studyUsed(long millis) { prefs.edit().putLong("study_used_ms", millis).apply(); }

    Set<String> studyExemptions() {
        var exemptions = new HashSet<>(exceptions(true));
        exemptions.addAll(exceptions(false));
        var pm = context.getPackageManager();
        var home = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME);
        for (var activity : pm.queryIntentActivities(home, PackageManager.ResolveInfoFlags.of(0))) {
            exemptions.add(activity.activityInfo.packageName);
        }
        exemptions.add("android");
        exemptions.add("com.android.systemui");
        var permissionSettings = new Intent("android.intent.action.MANAGE_PERMISSIONS");
        var controller = pm.resolveActivity(permissionSettings, PackageManager.ResolveInfoFlags.of(PackageManager.MATCH_SYSTEM_ONLY));
        if (controller != null) exemptions.add(controller.activityInfo.packageName);
        var telecom = context.getSystemService(TelecomManager.class);
        if (telecom != null) {
            var dialer = telecom.getDefaultDialerPackage();
            if (dialer != null) exemptions.add(dialer);
        }
        return exemptions;
    }

    void prepareStudy(String id, String subject, long endsAt, Set<String> exemptions) {
        prefs.edit().putString("study_id", id).putString("study_subject", subject).putLong("study_end", endsAt)
                .putStringSet("study_session_exemptions", Set.copyOf(exemptions))
                .putInt("study_session_threshold_minutes", studyMinutes()).putInt("study_interval_alerts", 0)
                .remove("study_alerted").remove("study_alerts").remove("study_three_minute_alerts")
                .putLong("study_used_ms", 0L)
                .putBoolean("study_acknowledged", false)
                .putString(STUDY_STATUS_KEY, PENDING).apply();
    }

    FocusRule studyRule(long now) {
        int minutes = prefs.getInt("study_session_threshold_minutes", FocusRule.DEFAULT_STUDY_MINUTES);
        return FocusRule.study(now, studyEnd(), prefs.getStringSet("study_session_exemptions", Set.of()), minutes);
    }

    void studyAlert(int count) { prefs.edit().putInt("study_interval_alerts", count).apply(); }
    void finishStudy(String status) { prefs.edit().putString(STUDY_STATUS_KEY, status).apply(); }

    Set<String> exceptions(boolean ai) {
        return exceptions(ai, null);
    }

    Set<String> exceptions(boolean ai, Map<String, String> installed) {
        var saved = prefs.getStringSet(ai ? AI_EXCEPTIONS : OTHER_EXCEPTIONS, null);
        return saved != null ? Set.copyOf(saved) : defaultExceptions(ai, installed);
    }

    Set<String> defaultExceptions(boolean ai, Map<String, String> installed) {
        if (ai) return StudyExceptions.AI.keySet();
        var defaults = new HashSet<>(StudyExceptions.OTHER.keySet());
        var apps = installed == null ? installedApps() : installed;
        apps.forEach((pkg, label) -> {
            if (StudyExceptions.isM78(pkg, label)) defaults.add(pkg);
        });
        return defaults;
    }

    void setExceptions(boolean ai, Set<String> packages) {
        prefs.edit().putStringSet(ai ? AI_EXCEPTIONS : OTHER_EXCEPTIONS, Set.copyOf(packages)).apply();
    }

    Map<String, String> installedApps() {
        var labels = new HashMap<String, String>();
        var pm = context.getPackageManager();
        var intent = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
        for (var item : pm.queryIntentActivities(intent, PackageManager.ResolveInfoFlags.of(0))) {
            var app = item.activityInfo.applicationInfo;
            labels.put(app.packageName, app.loadLabel(pm).toString());
        }
        return labels;
    }

    boolean bedtimeEnabled() { return bedtimeSince() > 0; }
    long bedtimeSince() { return prefs.getLong("bedtime_since", 0); }
    String bedtimeStatus() { return prefs.getString("bedtime_status", IDLE); }
    int bedtimeStart() { return prefs.getInt("bedtime_start_minutes", BedtimeWindow.DEFAULT_START); }
    int bedtimeEnd() { return prefs.getInt("bedtime_end_minutes", BedtimeWindow.DEFAULT_END); }
    int bedtimeMinutes() { return prefs.getInt("bedtime_threshold_minutes", FocusRule.DEFAULT_BEDTIME_MINUTES); }

    BedtimeWindow bedtimeWindow(long now) {
        return BedtimeWindow.at(now, ZoneId.systemDefault(), bedtimeStart(), bedtimeEnd());
    }

    boolean saveBedtimeSettings(int start, int end, int minutes, long now) {
        if (!BedtimeWindow.validSettings(start, end, minutes)) throw new IllegalArgumentException("Invalid bedtime settings");
        if (start == bedtimeStart() && end == bedtimeEnd() && minutes == bedtimeMinutes()) return false;
        var edit = prefs.edit().putInt("bedtime_start_minutes", start).putInt("bedtime_end_minutes", end)
                .putInt("bedtime_threshold_minutes", minutes).remove(BEDTIME_ALERT_AT_KEY);
        if (bedtimeEnabled()) edit.putLong("bedtime_since", now);
        edit.apply();
        return true;
    }

    void enableBedtime(long now) {
        prefs.edit().putLong("bedtime_since", now).putString("bedtime_status", PENDING).apply();
    }

    void disableBedtime() {
        prefs.edit().remove("bedtime_since").putString("bedtime_status", STOPPED).apply();
    }

    void bedtimeStatus(String status) { prefs.edit().putString("bedtime_status", status).apply(); }

    long bedtimeAlertAt() { return prefs.getLong(BEDTIME_ALERT_AT_KEY, 0); }

    void bedtimeAlert(long measuredThrough) {
        prefs.edit().putLong(BEDTIME_ALERT_AT_KEY, measuredThrough).apply();
    }

    boolean bedtimeQqLinkage() { return prefs.getBoolean("bedtime_qq_linkage", true); }

    void setBedtimeQqLinkage(boolean enabled) {
        prefs.edit().putBoolean("bedtime_qq_linkage", enabled).apply();
    }

    long bedtimePresenceLastSync() { return prefs.getLong("bedtime_presence_last_sync", 0L); }

    void setBedtimePresenceLastSync(long epochMs) {
        prefs.edit().putLong("bedtime_presence_last_sync", epochMs).apply();
    }

    long bedtimeScreenOffSince() { return prefs.getLong(BEDTIME_SCREEN_OFF_SINCE_KEY, 0L); }

    void setBedtimeScreenOffSince(long epochMs) {
        if (epochMs <= 0L) prefs.edit().remove(BEDTIME_SCREEN_OFF_SINCE_KEY).apply();
        else prefs.edit().putLong(BEDTIME_SCREEN_OFF_SINCE_KEY, epochMs).apply();
    }

    boolean keepAliveEnabled() { return prefs.getBoolean(KEEP_ALIVE_ENABLED_KEY, false); }

    void setKeepAliveEnabled(boolean enabled) {
        prefs.edit().putBoolean(KEEP_ALIVE_ENABLED_KEY, enabled)
                .putString(KEEP_ALIVE_STATUS_KEY, enabled ? PENDING : STOPPED).apply();
    }

    String keepAliveStatus() { return prefs.getString(KEEP_ALIVE_STATUS_KEY, IDLE); }

    void keepAliveStatus(String status) { prefs.edit().putString(KEEP_ALIVE_STATUS_KEY, status).apply(); }

    boolean hideFromRecents() { return prefs.getBoolean(HIDE_FROM_RECENTS_KEY, true); }

    void setHideFromRecents(boolean hide) {
        prefs.edit().putBoolean(HIDE_FROM_RECENTS_KEY, hide).apply();
    }

    /** #28：本地快捷动作深链鉴权令牌（小爱捷径 / NFC 携带 ?token= 可免确认直达）。 */
    synchronized String quickActionToken() {
        String existing = prefs.getString("quick_action_token", "");
        if (existing != null && !existing.isBlank()) return existing;
        return rotateQuickActionToken();
    }

    synchronized String rotateQuickActionToken() {
        byte[] raw = new byte[18];
        new SecureRandom().nextBytes(raw);
        String token = Base64.getUrlEncoder().withoutPadding().encodeToString(raw);
        prefs.edit().putString("quick_action_token", token).commit();
        return token;
    }
}
