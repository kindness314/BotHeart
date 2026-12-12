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
import java.util.Map;
import org.json.JSONArray;
import org.json.JSONObject;

/** HyperOS / Android 桌面微件：显示下一节日程/情绪状态，提供私聊、日程与「我睡了」一键入口。 */
public final class CompanionWidgetProvider extends AppWidgetProvider {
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

    private static void updateOne(Context context, AppWidgetManager manager, int widgetId) {
        var views = new RemoteViews(context.getPackageName(), R.layout.companion_widget);
        var focus = new FocusStore(context);
        var chatPrefs = context.getSharedPreferences("chat_state", Context.MODE_PRIVATE);

        String emotion = chatPrefs.getString("widget_emotion", "");
        String title = emotion.isEmpty() ? "BotHeart · 心" : "BotHeart · " + emotion;
        views.setTextViewText(R.id.widget_title, title);

        String badge = focus.bedtimeEnabled()
                ? "睡前守护 " + formatClock(focus.bedtimeStart()) + "–" + formatClock(focus.bedtimeEnd())
                : "睡前守护未开";
        views.setTextViewText(R.id.widget_badge, badge);

        String summary = findNextCachedEvent(context, System.currentTimeMillis());
        if (summary.isEmpty()) {
            String notice = chatPrefs.getString("widget_notice", "");
            summary = notice.isEmpty() ? "点下方直达私聊、日程，或睡前一按停催睡" : notice;
        }
        views.setTextViewText(R.id.widget_primary, summary);

        views.setOnClickPendingIntent(R.id.widget_header, openSectionIntent(context, "chat", 810));
        views.setOnClickPendingIntent(R.id.widget_primary, openSectionIntent(context, "calendar", 811));
        views.setOnClickPendingIntent(R.id.widget_btn_chat, openSectionIntent(context, "chat", 812));
        views.setOnClickPendingIntent(R.id.widget_btn_calendar, openSectionIntent(context, "calendar", 813));
        views.setOnClickPendingIntent(R.id.widget_btn_sleep, sleepActionIntent(context, 814));

        manager.updateAppWidget(widgetId, views);
    }

    private static PendingIntent openSectionIntent(Context context, String section, int reqCode) {
        var intent = new Intent(context, ComposeActivity.class)
                .putExtra("companion_section", section)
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

    private static String findNextCachedEvent(Context context, long nowMs) {
        var prefs = context.getSharedPreferences("calendar_cache", Context.MODE_PRIVATE);
        Map<String, ?> all = prefs.getAll();
        String best = "";
        long bestTs = Long.MAX_VALUE;
        for (var entry : all.entrySet()) {
            if (!entry.getKey().startsWith("json_") || !(entry.getValue() instanceof String raw)) continue;
            var candidate = nextEventSummary(raw, nowMs, ZoneId.systemDefault());
            if (candidate != null && candidate.startMs() < bestTs) {
                bestTs = candidate.startMs();
                best = candidate.label();
            }
        }
        return best;
    }

    record NextEvent(long startMs, String label) {}

    static NextEvent nextEventSummary(String rawJson, long nowMs, ZoneId zone) {
        if (rawJson == null || rawJson.isEmpty()) return null;
        try {
            var root = new JSONObject(rawJson);
            JSONArray events = root.optJSONArray("events");
            if (events == null) return null;
            long bestMs = Long.MAX_VALUE;
            String bestTitle = "";
            String bestLocation = "";
            for (int i = 0; i < events.length(); i++) {
                var item = events.optJSONObject(i);
                if (item == null || item.optBoolean("cancelled") || item.optLong("completed_at", 0L) > 0L) continue;
                String startsAt = item.optString("starts_at", "");
                if (startsAt.isEmpty()) continue;
                long startMs = OffsetDateTime.parse(startsAt).toInstant().toEpochMilli();
                if (startMs < nowMs - 15 * 60_000L || startMs >= bestMs) continue;
                bestMs = startMs;
                bestTitle = item.optString("title", "").trim();
                String loc = item.optString("location", "").trim();
                bestLocation = "—".equals(loc) ? "" : loc;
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
