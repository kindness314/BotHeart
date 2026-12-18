package org.botheart.companion;

import android.app.role.RoleManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.media.MediaRecorder;
import android.provider.Settings;

/** 系统默认数字助理状态检测、引导跳转与语音偏好持久化。 */
public final class AssistantStatusHelper {
    public static final String AUDIO_SOURCE_MIC = "mic";
    public static final String AUDIO_SOURCE_VOICE_REC = "voice_recognition";

    private static final String PREFS = "heart_assistant_prefs";
    private static final String KEY_TTS_MUTED = "tts_muted";
    private static final String KEY_AUTO_LISTEN = "auto_listen";
    private static final String KEY_AUTO_CONTINUE = "auto_continue";
    private static final String KEY_AUDIO_SOURCE = "voice_audio_source";
    private static final String KEY_WAKE_VERIFY = "wake_secondary_verify";
    private static final String KEY_BARGE_IN = "voice_barge_in";
    private static final String KEY_CHARGING_SCREEN_OFF_WAKE = "wake_charging_screen_off";

    private AssistantStatusHelper() {}

    public static boolean isDefaultAssistant(Context context) {
        if (context == null) return false;
        try {
            RoleManager rm = context.getSystemService(RoleManager.class);
            if (rm != null && rm.isRoleHeld(RoleManager.ROLE_ASSISTANT)) return true;
        } catch (Exception ignored) {
        }
        String pkg = context.getPackageName();
        try {
            String assistant = Settings.Secure.getString(context.getContentResolver(), "assistant");
            if (matchesPackage(assistant, pkg)) return true;
            String vis = Settings.Secure.getString(context.getContentResolver(), "voice_interaction_service");
            if (matchesPackage(vis, pkg)) return true;
        } catch (Exception ignored) {
        }
        return false;
    }

    static boolean matchesPackage(String componentString, String pkg) {
        if (componentString == null || componentString.isBlank() || pkg == null || pkg.isBlank()) {
            return false;
        }
        String trimmed = componentString.trim();
        int slash = trimmed.indexOf('/');
        if (slash <= 0) return false;
        return pkg.equals(trimmed.substring(0, slash));
    }

    public static void openAssistantSettings(Context context) {
        Intent[] candidates = new Intent[]{
                new Intent(Settings.ACTION_VOICE_INPUT_SETTINGS),
                new Intent(Settings.ACTION_MANAGE_DEFAULT_APPS_SETTINGS),
                new Intent(Settings.ACTION_SETTINGS),
        };
        for (Intent intent : candidates) {
            try {
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                context.startActivity(intent);
                return;
            } catch (Exception ignored) {
            }
        }
    }

    public static void launchOverlay(Context context) {
        if (HeartAssistantService.tryShowSession(false)) {
            return;
        }
        if (AssistantWindowHost.tryShow(context, false)) {
            return;
        }
        var intent = new Intent(context, HeartAssistantActivity.class);
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                | Intent.FLAG_ACTIVITY_CLEAR_TOP
                | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        context.startActivity(intent);
    }

    private static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    public static boolean isTtsMuted(Context context) {
        return prefs(context).getBoolean(KEY_TTS_MUTED, false);
    }

    public static void setTtsMuted(Context context, boolean muted) {
        prefs(context).edit().putBoolean(KEY_TTS_MUTED, muted).apply();
    }

    public static boolean isAutoListenEnabled(Context context) {
        return prefs(context).getBoolean(KEY_AUTO_LISTEN, true);
    }

    public static void setAutoListenEnabled(Context context, boolean enabled) {
        prefs(context).edit().putBoolean(KEY_AUTO_LISTEN, enabled).apply();
    }

    public static boolean isAutoContinueEnabled(Context context) {
        return prefs(context).getBoolean(KEY_AUTO_CONTINUE, true);
    }

    public static void setAutoContinueEnabled(Context context, boolean enabled) {
        prefs(context).edit().putBoolean(KEY_AUTO_CONTINUE, enabled).apply();
    }

    public static String getAudioSourceMode(Context context) {
        if (context == null) return AUDIO_SOURCE_MIC;
        String val = prefs(context).getString(KEY_AUDIO_SOURCE, AUDIO_SOURCE_MIC);
        return AUDIO_SOURCE_VOICE_REC.equals(val) ? AUDIO_SOURCE_VOICE_REC : AUDIO_SOURCE_MIC;
    }

    public static String cycleAudioSourceMode(Context context) {
        String next = AUDIO_SOURCE_VOICE_REC.equals(getAudioSourceMode(context))
                ? AUDIO_SOURCE_MIC
                : AUDIO_SOURCE_VOICE_REC;
        prefs(context).edit().putString(KEY_AUDIO_SOURCE, next).apply();
        return next;
    }

    public static int resolveAndroidAudioSource(Context context) {
        return AUDIO_SOURCE_VOICE_REC.equals(getAudioSourceMode(context))
                ? MediaRecorder.AudioSource.VOICE_RECOGNITION
                : MediaRecorder.AudioSource.MIC;
    }

    public static String audioSourceLabel(String mode) {
        return AUDIO_SOURCE_VOICE_REC.equals(mode)
                ? "语音识别音源（远场/低降噪 A/B）"
                : "标准麦克风（默认 · 带硬件增益）";
    }

    public static boolean isWakeVerifyEnabled(Context context) {
        return context == null || prefs(context).getBoolean(KEY_WAKE_VERIFY, true);
    }

    public static void setWakeVerifyEnabled(Context context, boolean enabled) {
        prefs(context).edit().putBoolean(KEY_WAKE_VERIFY, enabled).apply();
    }

    public static boolean isBargeInEnabled(Context context) {
        return context == null || prefs(context).getBoolean(KEY_BARGE_IN, true);
    }

    public static void setBargeInEnabled(Context context, boolean enabled) {
        prefs(context).edit().putBoolean(KEY_BARGE_IN, enabled).apply();
    }

    public static boolean isChargingScreenOffWakeEnabled(Context context) {
        return context != null && prefs(context).getBoolean(KEY_CHARGING_SCREEN_OFF_WAKE, false);
    }

    public static void setChargingScreenOffWakeEnabled(Context context, boolean enabled) {
        prefs(context).edit().putBoolean(KEY_CHARGING_SCREEN_OFF_WAKE, enabled).apply();
    }
}
