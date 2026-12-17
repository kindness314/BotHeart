package org.botheart.companion;

import android.app.Notification;
import android.app.RemoteInput;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.provider.Settings;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Phase 3：按需开启的系统通知监听服务。
 * 能力：读取未读通知摘要供「心」语音播报，并通过系统 RemoteInput 免切屏快捷回复（经主人确认卡片点击后执行）。
 * 隐私边界：自动过滤验证码/银行/支付类敏感通知，不持久落盘第三方通知正文。
 */
public final class HeartNotificationListener extends NotificationListenerService {
    private static final AtomicReference<HeartNotificationListener> INSTANCE = new AtomicReference<>(null);
    private static final String[] SENSITIVE_NOTICE_KEYWORDS = {
            "验证码", "校验码", "动态码", "安全码", "支付密码", "交易密码", "银行卡",
            "verification code", "security code", "one-time", "otp", "passcode", "pin code"
    };

    @Override
    public void onListenerConnected() {
        super.onListenerConnected();
        INSTANCE.set(this);
    }

    @Override
    public void onListenerDisconnected() {
        INSTANCE.compareAndSet(this, null);
        super.onListenerDisconnected();
    }

    public static boolean isConnected() {
        return INSTANCE.get() != null;
    }

    public static boolean isPermissionGranted(Context context) {
        if (context == null) return false;
        if (isConnected()) return true;
        try {
            String flat = Settings.Secure.getString(
                    context.getContentResolver(), "enabled_notification_listeners");
            if (flat == null || flat.isEmpty()) return false;
            String expected = new ComponentName(context, HeartNotificationListener.class).flattenToString();
            return flat.contains(expected) || flat.contains(context.getPackageName() + "/");
        } catch (Exception ignored) {
            return false;
        }
    }

    public static void openSettings(Context context) {
        Intent[] candidates = new Intent[]{
                new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS),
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

    static boolean isSensitiveNotification(String title, String text) {
        String combined = ((title == null ? "" : title) + " " + (text == null ? "" : text))
                .toLowerCase(Locale.ROOT);
        for (String kw : SENSITIVE_NOTICE_KEYWORDS) {
            if (combined.contains(kw)) return true;
        }
        return false;
    }

    public static PhoneActionExecutor.Result readNotifications(Context context, String appFilter, int limit) {
        HeartNotificationListener svc = INSTANCE.get();
        if (svc == null) {
            return new PhoneActionExecutor.Result(
                    false,
                    "尚未开启 BotHeart 通知使用权，请在「连接设置 → 通知摘要与快捷回复」中授权后再试。",
                    null);
        }
        try {
            StatusBarNotification[] active = svc.getActiveNotifications();
            if (active == null || active.length == 0) {
                return new PhoneActionExecutor.Result(true, "当前没有未读系统通知。", null);
            }
            String selfPkg = context.getPackageName();
            String filterNorm = appFilter == null ? "" : appFilter.trim().toLowerCase(Locale.ROOT);
            int maxItems = Math.max(1, Math.min(20, limit));
            var items = new JSONArray();
            var summarySb = new StringBuilder();
            int skippedSensitive = 0;

            for (StatusBarNotification sbn : active) {
                if (items.length() >= maxItems) break;
                if (sbn == null || selfPkg.equals(sbn.getPackageName())) continue;
                Notification n = sbn.getNotification();
                if (n == null) continue;
                if ((n.flags & Notification.FLAG_ONGOING_EVENT) != 0
                        || (n.flags & Notification.FLAG_GROUP_SUMMARY) != 0) {
                    continue;
                }
                Bundle extras = n.extras;
                String title = charSeqToString(extras == null ? null : extras.getCharSequence(Notification.EXTRA_TITLE));
                String text = charSeqToString(extras == null ? null : extras.getCharSequence(Notification.EXTRA_TEXT));
                if (title.isEmpty() && text.isEmpty()) continue;

                String appLabel = resolveAppLabel(context, sbn.getPackageName());
                if (!filterNorm.isEmpty()) {
                    String hay = (appLabel + " " + sbn.getPackageName()).toLowerCase(Locale.ROOT);
                    if (!hay.contains(filterNorm)) continue;
                }
                if (isSensitiveNotification(title, text)) {
                    skippedSensitive++;
                    continue;
                }

                boolean canReply = findReplyAction(n) != null;
                String shortText = text.length() > 80 ? text.substring(0, 80) + "…" : text;
                var row = new JSONObject()
                        .put("key", sbn.getKey())
                        .put("app", appLabel)
                        .put("title", title.length() > 40 ? title.substring(0, 40) : title)
                        .put("text", shortText)
                        .put("can_reply", canReply);
                items.put(row);

                if (summarySb.length() < 260) {
                    if (summarySb.length() > 0) summarySb.append("；");
                    summarySb.append("[").append(appLabel).append("] ").append(title);
                    if (!shortText.isEmpty()) summarySb.append("：").append(shortText);
                }
            }

            if (items.length() == 0) {
                String msg = skippedSensitive > 0
                        ? "当前没有可播报的普通通知（已自动跳过 " + skippedSensitive + " 条验证码/敏感通知）。"
                        : "当前没有匹配的未读通知。";
                return new PhoneActionExecutor.Result(true, msg, null);
            }

            var details = new JSONObject()
                    .put("count", items.length())
                    .put("skipped_sensitive", skippedSensitive)
                    .put("notifications_json", items.toString());
            String msg = "读到 " + items.length() + " 条未读通知：" + summarySb;
            return new PhoneActionExecutor.Result(true, msg, details);
        } catch (Exception err) {
            return new PhoneActionExecutor.Result(false, "读取通知失败：" + err.getMessage(), null);
        }
    }

    public static PhoneActionExecutor.Result replyNotification(String key, String replyText) {
        HeartNotificationListener svc = INSTANCE.get();
        if (svc == null) {
            return new PhoneActionExecutor.Result(false, "通知服务未连接，请先开启 BotHeart 通知使用权。", null);
        }
        if (key == null || key.isBlank() || replyText == null || replyText.isBlank()) {
            return new PhoneActionExecutor.Result(false, "通知标识或回复正文不能为空。", null);
        }
        try {
            StatusBarNotification[] active = svc.getActiveNotifications();
            if (active == null) {
                return new PhoneActionExecutor.Result(false, "未找到活跃通知，可能已被划掉。", null);
            }
            for (StatusBarNotification sbn : active) {
                if (sbn != null && key.equals(sbn.getKey())) {
                    Notification.Action action = findReplyAction(sbn.getNotification());
                    if (action == null || action.actionIntent == null) {
                        return new PhoneActionExecutor.Result(false, "该通知不支持系统快捷回复。", null);
                    }
                    RemoteInput[] inputs = action.getRemoteInputs();
                    if (inputs == null || inputs.length == 0) {
                        return new PhoneActionExecutor.Result(false, "该通知缺少快捷回复输入框。", null);
                    }
                    var fillIn = new Intent();
                    var bundle = new Bundle();
                    bundle.putCharSequence(inputs[0].getResultKey(), replyText);
                    RemoteInput.addResultsToIntent(inputs, fillIn, bundle);
                    action.actionIntent.send(svc, 0, fillIn);
                    return new PhoneActionExecutor.Result(true, "已通过系统通知快捷回复发出消息。", null);
                }
            }
            return new PhoneActionExecutor.Result(false, "这条通知已消失，无法再快捷回复。", null);
        } catch (Exception err) {
            return new PhoneActionExecutor.Result(false, "快捷回复失败：" + err.getMessage(), null);
        }
    }

    private static Notification.Action findReplyAction(Notification notification) {
        if (notification == null || notification.actions == null) return null;
        for (Notification.Action action : notification.actions) {
            if (action == null || action.actionIntent == null) continue;
            RemoteInput[] inputs = action.getRemoteInputs();
            if (inputs != null && inputs.length > 0) {
                return action;
            }
        }
        return null;
    }

    private static String charSeqToString(CharSequence cs) {
        return cs == null ? "" : cs.toString().replaceAll("\\s+", " ").trim();
    }

    private static String resolveAppLabel(Context ctx, String pkg) {
        if (pkg == null || pkg.isEmpty()) return "应用";
        try {
            PackageManager pm = ctx.getPackageManager();
            CharSequence cs = pm.getApplicationLabel(pm.getApplicationInfo(pkg, 0));
            return cs == null || cs.length() == 0 ? pkg : cs.toString().trim();
        } catch (Exception ignored) {
            return pkg;
        }
    }
}
