package org.botheart.companion;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.widget.RemoteViews;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.List;
import org.json.JSONArray;
import org.json.JSONObject;

/** HyperOS / Android 桌面微件：显示下一节日程/情绪状态，提供私聊、日程与「我睡了」一键入口。 */
public final class CompanionWidgetProvider extends AppWidgetProvider {
    public static final String SECTION_EXTRA = "monitor_section";
    private static final DateTimeFormatter CLOCK_FMT = DateTimeFormatter.ofPattern("HH:mm");
    private static final DateTimeFormatter DAY_CLOCK_FMT = DateTimeFormatter.ofPattern("MM-dd HH:mm");

    static void requestUpdate(Context context) {
        try {
            var app = context.getApplicationContext();
            var manager = AppWidgetManager.getInstance(app);
            int[] ids = manager.getAppWidgetIds(new ComponentName(app, CompanionWidgetProvider.class));
            if (ids != null && ids.length > 0) {
                for (int id : ids) updateOne(app, manager, id);
            }
        } catch (Exception ignored) { }
    }

    @Override
    public void onUpdate(Context context, AppWidgetManager appWidgetManager, int[] appWidgetIds) {
        for (int id : appWidgetIds) {
            updateOne(context, appWidgetManager, id);
        }
    }

    private static boolean hasPairedCredential(Context context) {
        String encrypted = context.getSharedPreferences("chat_device", Context.MODE_PRIVATE).getString("token", "");
        return encrypted != null && !encrypted.isEmpty();
    }

    private static void updateOne(Context context, AppWidgetManager manager, int widgetId) {
        var views = new RemoteViews(context.getPackageName(), R.layout.companion_widget);
        var focus = new FocusStore(context);
        boolean paired = hasPairedCredential(context);

        if (!paired) {
            views.setTextViewText(R.id.widget_title, "BotHeart · 未配对");
            views.setTextViewText(R.id.widget_badge, "打开 App 配对");
            views.setTextViewText(R.id.widget_primary, "未配对设备，轻点打开 BotHeart 完成配对");
        } else {
            var chatPrefs = context.getSharedPreferences("chat_state", Context.MODE_PRIVATE);
            String activeGen = ChatConnection.activePairingGen(context);
            String cachedGen = chatPrefs.getString("widget_gen", "");
            boolean scopeFresh = !activeGen.isEmpty() && activeGen.equals(cachedGen);
            String emotion = scopeFresh ? chatPrefs.getString("widget_emotion", "") : "";
            String title = emotion.isEmpty() ? "BotHeart · 心" : "BotHeart · " + emotion;
            views.setTextViewText(R.id.widget_title, title);

            String badge = focus.bedtimeEnabled()
                    ? "睡前守护 " + formatClock(focus.bedtimeStart()) + "–" + formatClock(focus.bedtimeEnd())
                    : "睡前守护未开";
            views.setTextViewText(R.id.widget_badge, badge);

            String expectedScope = scopeFresh ? chatPrefs.getString("widget_scope", "") : "";
            String summary = findNextCachedEvent(context, expectedScope, System.currentTimeMillis());
            if (summary.isEmpty()) {
                String notice = scopeFresh ? chatPrefs.getString("widget_notice", "") : "";
                summary = notice.isEmpty() ? "点下方直达私聊、日程，或睡前一按停催睡" : notice;
            }
            views.setTextViewText(R.id.widget_primary, summary);
        }

        views.setOnClickPendingIntent(R.id.widget_header, openSectionIntent(context, "chat", 810));
        views.setOnClickPendingIntent(R.id.widget_primary, openSectionIntent(context, paired ? "calendar" : "chat", 811));
        views.setOnClickPendingIntent(R.id.widget_btn_chat, openSectionIntent(context, "chat", 812));
        views.setOnClickPendingIntent(R.id.widget_btn_calendar, openSectionIntent(context, "calendar", 813));
        views.setOnClickPendingIntent(R.id.widget_btn_sleep, sleepActionIntent(context, 814));

        manager.updateAppWidget(widgetId, views);
    }

    private static PendingIntent openSectionIntent(Context context, String section, int reqCode) {
        var intent = new Intent(context, ComposeActivity.class)
                .putExtra(SECTION_EXTRA, section)
                .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        return PendingIntent.getActivity(
                context, reqCode, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private static PendingIntent sleepActionIntent(Context context, int reqCode) {
        var intent = new Intent(Intent.ACTION_VIEW, Uri.parse("botheart://action/sleep"), context, QuickActionActivity.class)
                .setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        return PendingIntent.getActivity(
                context, reqCode, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    static String formatClock(int minutesOfDay) {
        int safe = ((minutesOfDay % 1440) + 1440) % 1440;
        return String.format(java.util.Locale.US, "%02d:%02d", safe / 60, safe % 60);
    }

    private static String findNextCachedEvent(Context context, String scope, long nowMs) {
        if (scope == null || scope.isEmpty()) return "";
        var prefs = context.getSharedPreferences("calendar_cache", Context.MODE_PRIVATE);
        String raw = prefs.getString("json_" + scope, null);
        var matched = nextEventSummary(raw, nowMs, ZoneId.systemDefault());
        return matched == null ? "" : matched.label();
    }

    static boolean isEventCompleted(JSONObject item) {
        if (item == null || !item.has("completed_at") || item.isNull("completed_at")) return false;
        Object raw = item.opt("completed_at");
        if (raw instanceof Number n) return n.longValue() > 0L;
        if (raw instanceof Boolean b) return b;
        String text = String.valueOf(raw).trim();
        return !text.isEmpty() && !"0".equals(text) && !"false".equalsIgnoreCase(text) && !"null".equalsIgnoreCase(text);
    }

    record NextEvent(long startMs, String label) {}

    /** 解析真实 /companion/v1/agenda 缓存结构（personal + campus.events，并兼容旧顶层 events）。 */
    static NextEvent nextEventSummary(String rawJson, long nowMs, ZoneId zone) {
        if (rawJson == null || rawJson.isEmpty()) return null;
        try {
            var root = new JSONObject(rawJson);
            List<JSONArray> pools = new ArrayList<>(3);
            JSONArray personal = root.optJSONArray("personal");
            if (personal != null) pools.add(personal);
            JSONObject campus = root.optJSONObject("campus");
            if (campus != null) {
                JSONArray campusEvents = campus.optJSONArray("events");
                if (campusEvents != null) pools.add(campusEvents);
            }
            JSONArray legacyEvents = root.optJSONArray("events");
            if (legacyEvents != null) pools.add(legacyEvents);
            if (pools.isEmpty()) return null;

            long bestMs = Long.MAX_VALUE;
            String bestTitle = "";
            String bestLocation = "";
            for (JSONArray pool : pools) {
                for (int i = 0; i < pool.length(); i++) {
                    var item = pool.optJSONObject(i);
                    if (item == null || item.optBoolean("cancelled") || isEventCompleted(item)) continue;
                    String startsAt = item.optString("starts_at", "").trim();
                    if (startsAt.isEmpty()) continue;
                    long startMs;
                    try {
                        startMs = OffsetDateTime.parse(startsAt).toInstant().toEpochMilli();
                    } catch (Exception ignored) {
                        continue;
                    }
                    if (startMs < nowMs - 15 * 60_000L || startMs >= bestMs) continue;
                    bestMs = startMs;
                    bestTitle = item.optString("title", "").trim();
                    String loc = item.optString("location", "").trim();
                    bestLocation = "—".equals(loc) ? "" : loc;
                }
            }
            if (bestTitle.isEmpty()) return null;
            var when = Instant.ofEpochMilli(bestMs).atZone(zone);
            var today = Instant.ofEpochMilli(nowMs).atZone(zone).toLocalDate();
            String prefix = when.toLocalDate().equals(today)
                    ? "接下来 " + CLOCK_FMT.format(when)
                    : DAY_CLOCK_FMT.format(when);
            String locSuffix = bestLocation.isEmpty() ? "" : " · " + bestLocation;
            return new NextEvent(bestMs, prefix + " " + bestTitle + locSuffix);
        } catch (Exception ignored) {
            return null;
        }
    }
}
