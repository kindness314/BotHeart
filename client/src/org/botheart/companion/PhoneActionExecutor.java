package org.botheart.companion;

import android.Manifest;
import android.app.KeyguardManager;
import android.app.NotificationManager;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraManager;
import android.media.AudioManager;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.Uri;
import android.os.BatteryManager;
import android.provider.AlarmClock;
import android.provider.CalendarContract;
import android.provider.ContactsContract;
import android.provider.Settings;
import android.util.Log;
import android.view.KeyEvent;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Calendar;
import java.util.List;
import java.util.Locale;
import java.util.TimeZone;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * 手机端受控原生动作执行器（Phase 2）。
 * 严格按服务端白名单动作执行系统级 Intent / Manager API，并返回真实可核验回执。
 */
public final class PhoneActionExecutor {
    public record Result(boolean ok, String message, JSONObject details) {
        static Result ok(String message) { return new Result(true, message, null); }
        static Result fail(String message) { return new Result(false, message, null); }
    }

    private static final ExecutorService RECEIPT_EXECUTOR = Executors.newFixedThreadPool(2);
    private static final AtomicBoolean TORCH_STATE = new AtomicBoolean(false);
    private static volatile boolean torchCallbackRegistered = false;

    private PhoneActionExecutor() {}

    public record ConfirmBrief(
            boolean valid,
            String summary,
            String rejectReason,
            HeartNotificationListener.ReplyTarget boundNotice) {}

    public static Result execute(Context context, JSONObject actionObj) {
        return execute(context, actionObj, false, null);
    }

    public static Result execute(Context context, JSONObject actionObj, boolean confirmedByUser) {
        return execute(context, actionObj, confirmedByUser, null);
    }

    public static Result execute(
            Context context,
            JSONObject actionObj,
            boolean confirmedByUser,
            HeartNotificationListener.ReplyTarget boundNotice) {
        if (context == null || actionObj == null) {
            return Result.fail("手机端动作参数为空。");
        }
        Context app = context.getApplicationContext();
        String action = actionObj.optString("action", "").trim();
        JSONObject params = actionObj.optJSONObject("params");
        if (params == null) params = new JSONObject();
        if (requiresUnlockedDevice(action, params) && isDeviceLocked(app)) {
            return Result.fail("手机当前处于锁屏状态，请先解锁后再为你执行这项涉及隐私的操作。");
        }
        // P0-3：高风险外部通信与通知回复由执行器入口硬性要求已获主人确认，不依赖单一调用方
        if (!confirmedByUser && ("communicate".equals(action) || "reply_notification".equals(action))) {
            return Result.fail("安全拦截：该操作需要主人在手机确认卡片点击「确认执行」后才能执行。");
        }
        try {
            return switch (action) {
                case "set_alarm" -> setAlarm(app, params);
                case "set_timer" -> setTimer(app, params);
                case "show_alarms" -> showAlarms(app);
                case "open_app" -> openApp(app, params);
                case "control" -> controlDevice(app, params);
                case "navigate" -> navigate(app, params);
                case "communicate" -> communicate(app, params);
                case "calendar_add" -> addCalendarEvent(app, params);
                case "read_notifications" -> HeartNotificationListener.readNotifications(
                        app, params.optString("app_name", ""), params.optInt("limit", 8));
                case "reply_notification" -> HeartNotificationListener.replyNotification(
                        app,
                        params.optString("notification_key", ""),
                        params.optString("reply_text", ""),
                        params.optString("recipient_label", ""),
                        boundNotice);
                case "ui_inspect" -> HeartAccessibilityService.inspectScreen(
                        params.optInt("max_nodes", 60),
                        params.optBoolean("include_vision", false));
                case "ui_act" -> HeartAccessibilityService.performUiAct(params, confirmedByUser);
                case "media_control" -> controlMedia(app, params);
                case "device_status" -> readDeviceStatus(app);
                case "find_contact" -> findContact(app, params);
                case "run_scene" -> runScene(app, params);
                case "open_deeplink" -> DeepLinkRegistry.open(app, params);
                default -> Result.fail("手机端不支持该动作：" + action);
            };
        } catch (Exception err) {
            String reason = err.getMessage();
            return Result.fail("执行失败：" + (reason == null || reason.isBlank() ? err.getClass().getSimpleName() : reason));
        }
    }

    static boolean isDeviceLocked(Context ctx) {
        try {
            KeyguardManager km = (KeyguardManager) ctx.getSystemService(Context.KEYGUARD_SERVICE);
            // fail-closed：无法确定锁屏状态时一律按已锁屏处理，保护隐私
            return km == null || km.isKeyguardLocked();
        } catch (Exception ignored) {
            return true;
        }
    }

    static boolean requiresUnlockedDevice(String action) {
        return requiresUnlockedDevice(action, null);
    }

    static boolean requiresUnlockedDevice(String action, JSONObject params) {
        if (action == null) return true;
        return switch (action) {
            case "open_app", "open_deeplink", "read_notifications", "reply_notification",
                    "find_contact", "communicate", "ui_inspect", "ui_act",
                    "navigate", "calendar_add", "run_scene", "show_alarms" -> true;
            case "control" -> {
                String target = params == null ? "" : params.optString("target", "").trim().toLowerCase(Locale.ROOT);
                // 锁屏仅允许手电筒与媒体音量，其余（勿扰/设置页/闹钟铃声音量）均需解锁
                yield !("flashlight".equals(target) || "media_volume".equals(target));
            }
            default -> false;
        };
    }

    /** 构造本机真实核验后的高风险确认信息；通知失效或属敏感通知时直接标记 invalid 禁止弹出确认。 */
    static ConfirmBrief prepareConfirm(Context ctx, JSONObject actionObj) {
        if (actionObj == null) {
            return new ConfirmBrief(false, "", "动作参数为空。", null);
        }
        String action = actionObj.optString("action", "").trim();
        JSONObject params = actionObj.optJSONObject("params");
        String fallback = actionObj.optString("summary", "执行手机操作");
        if (params == null) {
            return new ConfirmBrief(true, fallback, "", null);
        }
        if ("reply_notification".equals(action)) {
            String key = params.optString("notification_key", "");
            String replyText = params.optString("reply_text", "");
            HeartNotificationListener.ReplyTarget real = HeartNotificationListener.lookupReplyPreview(ctx, key);
            if (real == null) {
                return new ConfirmBrief(false, "", "对应通知已消失、不支持快捷回复或属于敏感通知，已自动拒绝。", null);
            }
            String who = real.title().isEmpty() ? real.appLabel() : (real.appLabel() + " · " + real.title());
            return new ConfirmBrief(true, "快捷回复「" + who + "」：\n" + replyText, "", real);
        }
        if ("communicate".equals(action)) {
            String kind = params.optString("kind", "").trim().toLowerCase(Locale.ROOT);
            String target = params.optString("target", "").trim();
            String body = params.optString("body", "").trim();
            String resolved = resolveCommunicateDisplay(ctx, target);
            if ("dial".equals(kind)) {
                return new ConfirmBrief(true, "准备拨号给 " + resolved, "", null);
            }
            if ("sms".equals(kind)) {
                return new ConfirmBrief(true, "准备给 " + resolved + " 写短信：\n" + body, "", null);
            }
        }
        return new ConfirmBrief(true, fallback, "", null);
    }

    public static void postResultAsync(ChatConnection connection, String requestId, Result result) {
        if (connection == null || requestId == null || requestId.isBlank() || result == null) return;
        RECEIPT_EXECUTOR.execute(() -> {
            try {
                String msg = result.message() == null ? "" : result.message().trim();
                if (msg.length() > 380) {
                    msg = msg.substring(0, 379) + "…";
                }
                var body = new JSONObject()
                        .put("ok", result.ok())
                        .put("message", msg);
                if (result.details() != null && result.details().length() > 0) {
                    body.put("details", result.details());
                }
                connection.call("POST", "device-actions/" + requestId + "/result", body);
                Log.i("BotHeart", "phone action result posted: rid=" + requestId + " ok=" + result.ok());
            } catch (Throwable err) {
                Log.w("BotHeart", "phone action result post failed: rid=" + requestId + " " + err.getMessage(), err);
            }
        });
    }

    private static Result setAlarm(Context ctx, JSONObject params) {
        int hour = params.optInt("hour", -1);
        int minute = params.optInt("minute", -1);
        if (hour < 0 || hour > 23 || minute < 0 || minute > 59) {
            return Result.fail("闹钟时间无效。");
        }
        String message = params.optString("message", "").trim();
        boolean skipUi = params.optBoolean("skip_ui", true);

        var intent = new Intent(AlarmClock.ACTION_SET_ALARM)
                .putExtra(AlarmClock.EXTRA_HOUR, hour)
                .putExtra(AlarmClock.EXTRA_MINUTES, minute)
                .putExtra(AlarmClock.EXTRA_SKIP_UI, skipUi)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        if (!message.isEmpty()) {
            intent.putExtra(AlarmClock.EXTRA_MESSAGE, message);
        }
        JSONArray daysArr = params.optJSONArray("days");
        if (daysArr != null && daysArr.length() > 0) {
            var calendarDays = new ArrayList<Integer>();
            for (int i = 0; i < daysArr.length(); i++) {
                int isoDay = daysArr.optInt(i, -1);
                int calDay = isoToCalendarDay(isoDay);
                if (calDay > 0) calendarDays.add(calDay);
            }
            if (!calendarDays.isEmpty()) {
                intent.putIntegerArrayListExtra(AlarmClock.EXTRA_DAYS, calendarDays);
            }
        }
        ctx.startActivity(intent);
        String label = message.isEmpty() ? "" : "「" + message + "」";
        return Result.ok(String.format(Locale.ROOT, "已设置 %02d:%02d 闹钟%s。", hour, minute, label));
    }

    static int isoToCalendarDay(int isoDay) {
        return switch (isoDay) {
            case 1 -> Calendar.MONDAY;
            case 2 -> Calendar.TUESDAY;
            case 3 -> Calendar.WEDNESDAY;
            case 4 -> Calendar.THURSDAY;
            case 5 -> Calendar.FRIDAY;
            case 6 -> Calendar.SATURDAY;
            case 7 -> Calendar.SUNDAY;
            default -> -1;
        };
    }

    private static Result setTimer(Context ctx, JSONObject params) {
        int seconds = params.optInt("seconds", 0);
        if (seconds <= 0 || seconds > 86400) {
            return Result.fail("倒计时秒数无效。");
        }
        String message = params.optString("message", "").trim();
        boolean skipUi = params.optBoolean("skip_ui", true);
        var intent = new Intent(AlarmClock.ACTION_SET_TIMER)
                .putExtra(AlarmClock.EXTRA_LENGTH, seconds)
                .putExtra(AlarmClock.EXTRA_SKIP_UI, skipUi)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        if (!message.isEmpty()) {
            intent.putExtra(AlarmClock.EXTRA_MESSAGE, message);
        }
        ctx.startActivity(intent);
        String label = message.isEmpty() ? "" : "「" + message + "」";
        return Result.ok("已启动 " + formatDuration(seconds) + " 倒计时" + label + "。");
    }

    static String formatDuration(int totalSeconds) {
        int h = totalSeconds / 3600;
        int m = (totalSeconds % 3600) / 60;
        int s = totalSeconds % 60;
        var sb = new StringBuilder();
        if (h > 0) sb.append(h).append("小时");
        if (m > 0) sb.append(m).append("分钟");
        if (s > 0 || sb.length() == 0) sb.append(s).append("秒");
        return sb.toString();
    }

    private static Result showAlarms(Context ctx) {
        var intent = new Intent(AlarmClock.ACTION_SHOW_ALARMS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        ctx.startActivity(intent);
        return Result.ok("已打开系统闹钟列表。");
    }

    private static Result openApp(Context ctx, JSONObject params) {
        String appName = params.optString("app_name", "").trim();
        String explicitPkg = params.optString("package_name", "").trim();
        InstalledAppIndex.AppEntry match = InstalledAppIndex.resolveApp(ctx, appName, explicitPkg);
        if (match == null) {
            return Result.fail("手机上未找到可启动的应用「" + (appName.isEmpty() ? explicitPkg : appName) + "」。");
        }
        Intent launch = ctx.getPackageManager().getLaunchIntentForPackage(match.packageName());
        if (launch == null) {
            return Result.fail("无法获取应用「" + match.label() + "」的启动入口。");
        }
        launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        ctx.startActivity(launch);
        var details = new JSONObject();
        try {
            details.put("package", match.packageName()).put("label", match.label());
        } catch (Exception ignored) {}
        return new Result(true, "已打开「" + match.label() + "」。", details);
    }

    private static Result controlDevice(Context ctx, JSONObject params) throws Exception {
        String target = params.optString("target", "").trim().toLowerCase(Locale.ROOT);
        String action = params.optString("action", "").trim().toLowerCase(Locale.ROOT);
        return switch (target) {
            case "flashlight" -> controlFlashlight(ctx, action);
            case "media_volume" -> controlVolume(ctx, AudioManager.STREAM_MUSIC, "媒体音量", action, params);
            case "alarm_volume" -> controlVolume(ctx, AudioManager.STREAM_ALARM, "闹钟音量", action, params);
            case "ring_volume" -> controlVolume(ctx, AudioManager.STREAM_RING, "铃声音量", action, params);
            case "dnd" -> controlDnd(ctx, action);
            case "wifi_settings" -> openSettingsPage(ctx, Settings.ACTION_WIFI_SETTINGS, "Wi-Fi 设置");
            case "bluetooth_settings" -> openSettingsPage(ctx, Settings.ACTION_BLUETOOTH_SETTINGS, "蓝牙设置");
            case "display_settings" -> openSettingsPage(ctx, Settings.ACTION_DISPLAY_SETTINGS, "显示与亮度设置");
            case "sound_settings" -> openSettingsPage(ctx, Settings.ACTION_SOUND_SETTINGS, "声音与振动设置");
            default -> Result.fail("不支持的设备控制目标：" + target);
        };
    }

    private static Result controlFlashlight(Context ctx, String action) throws Exception {
        CameraManager cm = (CameraManager) ctx.getSystemService(Context.CAMERA_SERVICE);
        if (cm == null) return Result.fail("无法访问手电筒硬件。");
        ensureTorchCallback(cm);
        String cameraId = findBackFlashCamera(cm);
        if (cameraId == null) return Result.fail("未检测到可用的后置闪光灯。");
        boolean desired = switch (action) {
            case "on" -> true;
            case "off" -> false;
            case "toggle" -> !TORCH_STATE.get();
            default -> throw new IllegalArgumentException("手电筒仅支持 on/off/toggle");
        };
        cm.setTorchMode(cameraId, desired);
        TORCH_STATE.set(desired);
        return Result.ok(desired ? "已打开手电筒。" : "已关闭手电筒。");
    }

    private static void ensureTorchCallback(CameraManager cm) {
        if (torchCallbackRegistered) return;
        synchronized (PhoneActionExecutor.class) {
            if (torchCallbackRegistered) return;
            try {
                cm.registerTorchCallback(new CameraManager.TorchCallback() {
                    @Override
                    public void onTorchModeChanged(String cameraId, boolean enabled) {
                        TORCH_STATE.set(enabled);
                    }
                }, null);
                torchCallbackRegistered = true;
            } catch (Exception ignored) {
            }
        }
    }

    private static String findBackFlashCamera(CameraManager cm) throws Exception {
        String fallback = null;
        for (String id : cm.getCameraIdList()) {
            CameraCharacteristics c = cm.getCameraCharacteristics(id);
            Boolean hasFlash = c.get(CameraCharacteristics.FLASH_INFO_AVAILABLE);
            if (hasFlash == null || !hasFlash) continue;
            Integer facing = c.get(CameraCharacteristics.LENS_FACING);
            if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                return id;
            }
            if (fallback == null) fallback = id;
        }
        return fallback;
    }

    private static Result controlVolume(
            Context ctx, int stream, String label, String action, JSONObject params) {
        AudioManager am = (AudioManager) ctx.getSystemService(Context.AUDIO_SERVICE);
        if (am == null) return Result.fail("无法访问系统音频管理器。");
        int max = am.getStreamMaxVolume(stream);
        if (max <= 0) return Result.fail("当前无法调节" + label + "。");
        int current = am.getStreamVolume(stream);
        int targetVol;
        switch (action) {
            case "set" -> {
                int pct = Math.max(0, Math.min(100, params.optInt("value", 50)));
                targetVol = Math.round((pct / 100.0f) * max);
            }
            case "up" -> targetVol = Math.min(max, current + Math.max(1, max / 5));
            case "down" -> targetVol = Math.max(0, current - Math.max(1, max / 5));
            case "off" -> targetVol = 0;
            case "on" -> targetVol = Math.max(current, Math.max(1, max / 2));
            default -> {
                return Result.fail(label + "不支持动作：" + action);
            }
        }
        am.setStreamVolume(stream, targetVol, AudioManager.FLAG_SHOW_UI);
        int pctNow = Math.round((targetVol * 100.0f) / max);
        return Result.ok("已将" + label + "调至约 " + pctNow + "%。");
    }

    private static Result controlDnd(Context ctx, String action) {
        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) return Result.fail("无法访问勿扰模式服务。");
        if (!nm.isNotificationPolicyAccessGranted()) {
            var intent = new Intent(Settings.ACTION_NOTIFICATION_POLICY_ACCESS_SETTINGS)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            ctx.startActivity(intent);
            return Result.fail("尚未授予 BotHeart 勿扰权限，已打开系统勿扰授权页，授权后再试即可。");
        }
        boolean enable;
        switch (action) {
            case "on" -> enable = true;
            case "off" -> enable = false;
            case "toggle" -> enable = nm.getCurrentInterruptionFilter() == NotificationManager.INTERRUPTION_FILTER_ALL;
            default -> {
                return Result.fail("勿扰模式仅支持 on/off/toggle，不支持动作：" + action);
            }
        }
        nm.setInterruptionFilter(enable
                ? NotificationManager.INTERRUPTION_FILTER_PRIORITY
                : NotificationManager.INTERRUPTION_FILTER_ALL);
        boolean actualOn = nm.getCurrentInterruptionFilter() != NotificationManager.INTERRUPTION_FILTER_ALL;
        return Result.ok(actualOn ? "已开启勿扰模式。" : "已关闭勿扰模式。");
    }

    private static Result openSettingsPage(Context ctx, String settingsAction, String label) {
        var intent = new Intent(settingsAction).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        ctx.startActivity(intent);
        return Result.ok("已打开" + label + "。");
    }

    private static Result navigate(Context ctx, JSONObject params) {
        String destination = params.optString("destination", "").trim();
        if (destination.isEmpty()) return Result.fail("目的地不能为空。");
        String mode = params.optString("mode", "driving").trim().toLowerCase(Locale.ROOT);
        String encoded = URLEncoder.encode(destination, StandardCharsets.UTF_8);
        PackageManager pm = ctx.getPackageManager();

        // 优先高德地图
        if (isPackageInstalled(pm, "com.autonavi.minimap")) {
            int t = switch (mode) {
                case "transit" -> 1;
                case "walking" -> 2;
                case "riding" -> 3;
                default -> 0;
            };
            Uri uri = Uri.parse("amapuri://route/plan/?sourceApplication=BotHeart&dname=" + encoded + "&dev=0&t=" + t);
            var intent = new Intent(Intent.ACTION_VIEW, uri)
                    .setPackage("com.autonavi.minimap")
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            try {
                ctx.startActivity(intent);
                return Result.ok("已用高德地图打开前往「" + destination + "」的路线。");
            } catch (Exception ignored) {
            }
        }

        // 次选百度地图
        if (isPackageInstalled(pm, "com.baidu.BaiduMap")) {
            String bdMode = switch (mode) {
                case "walking" -> "walking";
                case "transit" -> "transit";
                case "riding" -> "riding";
                default -> "driving";
            };
            Uri uri = Uri.parse("baidumap://map/direction?destination=" + encoded + "&mode=" + bdMode + "&src=org.botheart.companion");
            var intent = new Intent(Intent.ACTION_VIEW, uri)
                    .setPackage("com.baidu.BaiduMap")
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            try {
                ctx.startActivity(intent);
                return Result.ok("已用百度地图打开前往「" + destination + "」的路线。");
            } catch (Exception ignored) {
            }
        }

        // 回退标准 geo: URI
        var geo = new Intent(Intent.ACTION_VIEW, Uri.parse("geo:0,0?q=" + encoded))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        ctx.startActivity(geo);
        return Result.ok("已拉起地图搜索「" + destination + "」。");
    }

    private static boolean isPackageInstalled(PackageManager pm, String pkg) {
        try {
            pm.getPackageInfo(pkg, 0);
            return true;
        } catch (Exception ignored) {
            return false;
        }
    }

    private static boolean isExplicitPhoneNumber(String raw) {
        if (raw == null) return false;
        String trimmed = raw.trim();
        return trimmed.matches("[+0-9*#\\-\\s()]{3,24}") && trimmed.replaceAll("[^0-9]", "").length() >= 3;
    }

    private static String resolveCommunicateDisplay(Context ctx, String target) {
        if (isExplicitPhoneNumber(target)) {
            return target.replaceAll("[^0-9+*#\\-]", "");
        }
        List<String> resolved = resolveContactNumbers(ctx, target);
        if (resolved.size() == 1) {
            return target + " (" + resolved.get(0) + ")";
        }
        if (resolved.size() > 1) {
            return target + "（存在多个匹配号码，建议先明确具体手机号）";
        }
        return target + "（通讯录未找到匹配号码）";
    }

    private static Result communicate(Context ctx, JSONObject params) {
        String kind = params.optString("kind", "").trim().toLowerCase(Locale.ROOT);
        String target = params.optString("target", "").trim();
        if (target.isEmpty()) return Result.fail("号码或联系人不能为空。");
        String digits = "";
        String displayTarget = target;
        if (isExplicitPhoneNumber(target)) {
            digits = target.replaceAll("[^0-9+*#\\-]", "");
            displayTarget = digits;
        } else {
            List<String> resolved = resolveContactNumbers(ctx, target);
            if (resolved.size() > 1) {
                return Result.fail("通讯录中「" + target + "」匹配到多个号码，请先通过查联系人确认具体号码后再发。");
            }
            if (resolved.size() == 1) {
                digits = resolved.get(0);
                displayTarget = target + " (" + digits + ")";
            }
        }
        if ("dial".equals(kind)) {
            if (digits.isEmpty()) {
                return Result.fail("未在通讯录中找到「" + target + "」的号码，请直接报手机号或在设置页授予通讯录权限。");
            }
            var intent = new Intent(Intent.ACTION_DIAL, Uri.parse("tel:" + Uri.encode(digits)))
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            ctx.startActivity(intent);
            return Result.ok("已为你打开拨号盘并填好号码 " + displayTarget + "。");
        }
        if ("sms".equals(kind)) {
            if (digits.isEmpty()) {
                return Result.fail("未在通讯录中找到「" + target + "」的手机号，无法填好短信收件人。");
            }
            String body = params.optString("body", "").trim();
            Uri uri = Uri.parse("smsto:" + Uri.encode(digits));
            var intent = new Intent(Intent.ACTION_SENDTO, uri)
                    .putExtra("sms_body", body)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            ctx.startActivity(intent);
            return Result.ok("已打开短信页面并填好草稿给 " + displayTarget + "。");
        }
        return Result.fail("不支持的通信动作：" + kind);
    }

    private static Result controlMedia(Context ctx, JSONObject params) {
        AudioManager am = (AudioManager) ctx.getSystemService(Context.AUDIO_SERVICE);
        if (am == null) return Result.fail("无法访问系统媒体音频服务。");
        String op = params.optString("op", "").trim().toLowerCase(Locale.ROOT);
        int keyCode = switch (op) {
            case "play_pause" -> KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE;
            case "play" -> KeyEvent.KEYCODE_MEDIA_PLAY;
            case "pause" -> KeyEvent.KEYCODE_MEDIA_PAUSE;
            case "next" -> KeyEvent.KEYCODE_MEDIA_NEXT;
            case "previous" -> KeyEvent.KEYCODE_MEDIA_PREVIOUS;
            case "stop" -> KeyEvent.KEYCODE_MEDIA_STOP;
            default -> -1;
        };
        if (keyCode < 0) return Result.fail("不支持的媒体操作：" + op);
        long now = android.os.SystemClock.uptimeMillis();
        am.dispatchMediaKeyEvent(new KeyEvent(now, now, KeyEvent.ACTION_DOWN, keyCode, 0));
        am.dispatchMediaKeyEvent(new KeyEvent(now, now + 15, KeyEvent.ACTION_UP, keyCode, 0));
        String msg = switch (op) {
            case "play_pause" -> "已切换媒体播放/暂停。";
            case "play" -> "已继续播放媒体。";
            case "pause" -> "已暂停媒体播放。";
            case "next" -> "已切到下一首。";
            case "previous" -> "已切回上一首。";
            case "stop" -> "已停止媒体播放。";
            default -> "已执行媒体控制。";
        };
        return Result.ok(msg);
    }

    private static Result readDeviceStatus(Context ctx) throws Exception {
        Intent batteryIntent = ctx.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        int level = batteryIntent != null ? batteryIntent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) : -1;
        int scale = batteryIntent != null ? batteryIntent.getIntExtra(BatteryManager.EXTRA_SCALE, 100) : 100;
        int batteryPct = (level >= 0 && scale > 0) ? Math.round((level * 100f) / scale) : -1;
        int status = batteryIntent != null ? batteryIntent.getIntExtra(BatteryManager.EXTRA_STATUS, -1) : -1;
        boolean charging = status == BatteryManager.BATTERY_STATUS_CHARGING
                || status == BatteryManager.BATTERY_STATUS_FULL;

        AudioManager am = (AudioManager) ctx.getSystemService(Context.AUDIO_SERVICE);
        int mediaPct = -1;
        boolean musicPlaying = false;
        if (am != null) {
            int max = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC);
            if (max > 0) mediaPct = Math.round((am.getStreamVolume(AudioManager.STREAM_MUSIC) * 100f) / max);
            musicPlaying = am.isMusicActive();
        }

        String networkType = "未联网";
        ConnectivityManager cm = (ConnectivityManager) ctx.getSystemService(Context.CONNECTIVITY_SERVICE);
        if (cm != null) {
            Network activeNet = cm.getActiveNetwork();
            NetworkCapabilities caps = activeNet != null ? cm.getNetworkCapabilities(activeNet) : null;
            if (caps != null) {
                if (caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) networkType = "Wi-Fi";
                else if (caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)) networkType = "移动数据";
                else if (caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) networkType = "VPN";
                else networkType = "已联网";
            }
        }

        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        boolean dndOn = nm != null && nm.getCurrentInterruptionFilter() != NotificationManager.INTERRUPTION_FILTER_ALL;

        var details = new JSONObject()
                .put("battery_pct", batteryPct)
                .put("charging", charging)
                .put("media_volume_pct", mediaPct)
                .put("network", networkType)
                .put("dnd", dndOn)
                .put("music_playing", musicPlaying);

        var sb = new StringBuilder();
        if (batteryPct >= 0) {
            sb.append("电量 ").append(batteryPct).append("%").append(charging ? "（充电中）" : "");
        }
        sb.append("，网络：").append(networkType);
        if (mediaPct >= 0) sb.append("，媒体音量 ").append(mediaPct).append("%");
        sb.append("，勿扰：").append(dndOn ? "开启" : "关闭");
        if (musicPlaying) sb.append("，正在播放音频");
        sb.append("。");
        return new Result(true, sb.toString(), details);
    }

    private static Result findContact(Context ctx, JSONObject params) throws Exception {
        String query = params.optString("query", "").trim();
        if (query.isEmpty()) return Result.fail("请提供联系人姓名。");
        if (ctx.checkSelfPermission(Manifest.permission.READ_CONTACTS) != PackageManager.PERMISSION_GRANTED) {
            return Result.fail("尚未授予 BotHeart 通讯录权限，请在「连接设置 → 通讯录模糊找人」中授权后再试。");
        }
        String[] projection = new String[]{
                ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
                ContactsContract.CommonDataKinds.Phone.NUMBER,
        };
        String selection = ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME + " LIKE ?";
        String[] args = new String[]{"%" + query + "%"};
        var matches = new JSONArray();
        var summary = new StringBuilder();
        try (Cursor c = ctx.getContentResolver().query(
                ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
                projection, selection, args,
                ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME + " ASC")) {
            if (c != null) {
                while (c.moveToNext() && matches.length() < 5) {
                    String name = c.getString(0);
                    String num = c.getString(1);
                    if (name == null || num == null) continue;
                    String cleanNum = num.replaceAll("\\s+", "");
                    matches.put(new JSONObject().put("name", name).put("number", cleanNum));
                    if (summary.length() > 0) summary.append("；");
                    summary.append(name).append("：").append(cleanNum);
                }
            }
        }
        if (matches.length() == 0) {
            return Result.fail("通讯录中未找到包含「" + query + "」的联系人。");
        }
        var details = new JSONObject()
                .put("count", matches.length())
                .put("contacts_json", matches.toString());
        return new Result(true, "找到联系人：" + summary + "。", details);
    }

    private static List<String> resolveContactNumbers(Context ctx, String query) {
        var exact = new ArrayList<String>();
        var fuzzy = new ArrayList<String>();
        if (ctx.checkSelfPermission(Manifest.permission.READ_CONTACTS) != PackageManager.PERMISSION_GRANTED) {
            return exact;
        }
        String qNorm = query == null ? "" : query.trim().toLowerCase(Locale.ROOT);
        try (Cursor c = ctx.getContentResolver().query(
                ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
                new String[]{ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME, ContactsContract.CommonDataKinds.Phone.NUMBER},
                ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME + " LIKE ?",
                new String[]{"%" + query + "%"},
                null)) {
            if (c != null) {
                while (c.moveToNext() && fuzzy.size() < 6) {
                    String name = c.getString(0);
                    String raw = c.getString(1);
                    String clean = raw == null ? "" : raw.replaceAll("[^0-9+*#\\-]", "");
                    if (clean.isEmpty()) continue;
                    if (name != null && name.trim().toLowerCase(Locale.ROOT).equals(qNorm)) {
                        if (!exact.contains(clean)) exact.add(clean);
                    }
                    if (!fuzzy.contains(clean)) fuzzy.add(clean);
                }
            }
        } catch (Exception ignored) {
        }
        return !exact.isEmpty() ? exact : fuzzy;
    }

    private static Result runScene(Context ctx, JSONObject params) throws Exception {
        String scene = params.optString("scene", "").trim().toLowerCase(Locale.ROOT);
        var done = new ArrayList<String>();
        var store = new FocusStore(ctx);
        switch (scene) {
            case "sleep" -> {
                Result vol = controlVolume(ctx, AudioManager.STREAM_MUSIC, "媒体音量", "set", new JSONObject().put("value", 15));
                if (vol.ok()) done.add("媒体音量调至 15%");
                NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
                if (nm != null && nm.isNotificationPolicyAccessGranted()) {
                    nm.setInterruptionFilter(NotificationManager.INTERRUPTION_FILTER_PRIORITY);
                    done.add("已开勿扰");
                }
                if (params.has("alarm_hour")) {
                    Result alarm = setAlarm(ctx, new JSONObject()
                            .put("hour", params.optInt("alarm_hour"))
                            .put("minute", params.optInt("alarm_minute", 0))
                            .put("message", "起床")
                            .put("skip_ui", true));
                    if (alarm.ok()) done.add(alarm.message());
                }
                BedtimePresenceReporter.reportSleepNow(ctx, store.bedtimeStart(), store.bedtimeEnd(), null);
                done.add("已同步入睡状态");
                return Result.ok("睡前场景已完成：" + String.join("，", done) + "。晚安。");
            }
            case "morning" -> {
                NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
                if (nm != null && nm.isNotificationPolicyAccessGranted()) {
                    nm.setInterruptionFilter(NotificationManager.INTERRUPTION_FILTER_ALL);
                    done.add("已关闭勿扰");
                }
                Result vol = controlVolume(ctx, AudioManager.STREAM_MUSIC, "媒体音量", "set", new JSONObject().put("value", 45));
                if (vol.ok()) done.add("媒体音量恢复 45%");
                BedtimePresenceReporter.reportManualWake(ctx, store.bedtimeStart(), store.bedtimeEnd(), null);
                Result st = readDeviceStatus(ctx);
                if (st.ok()) done.add(st.message());
                return Result.ok("早安场景已完成：" + String.join("，", done));
            }
            case "commute" -> {
                Result vol = controlVolume(ctx, AudioManager.STREAM_MUSIC, "媒体音量", "set", new JSONObject().put("value", 55));
                if (vol.ok()) done.add("媒体音量调至 55%");
                String dest = params.optString("destination", "").trim();
                if (!dest.isEmpty()) {
                    Result nav = navigate(ctx, new JSONObject().put("destination", dest).put("mode", "driving"));
                    if (nav.ok()) done.add(nav.message());
                }
                Result st = readDeviceStatus(ctx);
                if (st.ok()) done.add(st.message());
                return Result.ok("出门场景已完成：" + String.join("，", done));
            }
            default -> {
                return Result.fail("不支持的组合场景：" + scene);
            }
        }
    }

    private static Result addCalendarEvent(Context ctx, JSONObject params) {
        String title = params.optString("title", "").trim();
        long startMs = params.optLong("start_ms", 0L);
        long endMs = params.optLong("end_ms", 0L);
        String location = params.optString("location", "").trim();
        String description = params.optString("description", "").trim();
        if (title.isEmpty() || startMs <= 0L || endMs < startMs) {
            return Result.fail("日程标题或时间范围无效。");
        }
        if (ctx.checkSelfPermission(Manifest.permission.WRITE_CALENDAR) == PackageManager.PERMISSION_GRANTED) {
            long calendarId = findPrimaryWritableCalendarId(ctx);
            if (calendarId >= 0L) {
                var values = new ContentValues();
                values.put(CalendarContract.Events.CALENDAR_ID, calendarId);
                values.put(CalendarContract.Events.TITLE, title);
                values.put(CalendarContract.Events.DTSTART, startMs);
                long actualEnd = endMs > startMs ? endMs : (startMs + 15 * 60 * 1000L);
                values.put(CalendarContract.Events.DTEND, actualEnd);
                values.put(CalendarContract.Events.EVENT_TIMEZONE, TimeZone.getDefault().getID());
                if (!location.isEmpty()) values.put(CalendarContract.Events.EVENT_LOCATION, location);
                if (!description.isEmpty()) values.put(CalendarContract.Events.DESCRIPTION, description);
                Uri inserted = ctx.getContentResolver().insert(CalendarContract.Events.CONTENT_URI, values);
                if (inserted != null) {
                    return Result.ok("已将「" + title + "」写入系统日历。");
                }
            }
        }
        var intent = new Intent(Intent.ACTION_INSERT)
                .setData(CalendarContract.Events.CONTENT_URI)
                .putExtra(CalendarContract.Events.TITLE, title)
                .putExtra(CalendarContract.EXTRA_EVENT_BEGIN_TIME, startMs)
                .putExtra(CalendarContract.EXTRA_EVENT_END_TIME, endMs > startMs ? endMs : (startMs + 15 * 60 * 1000L))
                .putExtra(CalendarContract.Events.EVENT_LOCATION, location)
                .putExtra(CalendarContract.Events.DESCRIPTION, description)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        ctx.startActivity(intent);
        return Result.ok("已在系统日历预填「" + title + "」，点保存即可。");
    }

    private static long findPrimaryWritableCalendarId(Context ctx) {
        String[] projection = new String[]{
                CalendarContract.Calendars._ID,
                CalendarContract.Calendars.IS_PRIMARY,
                CalendarContract.Calendars.CALENDAR_ACCESS_LEVEL,
        };
        try (Cursor cursor = ctx.getContentResolver().query(
                CalendarContract.Calendars.CONTENT_URI, projection,
                CalendarContract.Calendars.VISIBLE + "=1", null, null)) {
            if (cursor == null) return -1L;
            long fallback = -1L;
            while (cursor.moveToNext()) {
                long id = cursor.getLong(0);
                int primary = cursor.getInt(1);
                int access = cursor.getInt(2);
                if (access < CalendarContract.Calendars.CAL_ACCESS_CONTRIBUTOR) continue;
                if (primary == 1) return id;
                if (fallback < 0L) fallback = id;
            }
            return fallback;
        } catch (Exception ignored) {
            return -1L;
        }
    }
}
