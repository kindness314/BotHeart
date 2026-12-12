package org.botheart.companion;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Person;
import android.app.RemoteInput;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONObject;

/** Handles Android notification shade direct quick-reply via RemoteInput. */
public final class ChatReplyReceiver extends BroadcastReceiver {
    static final String CHANNEL = "chat_reply";
    static final String ACTION_QUICK_REPLY = "org.botheart.companion.ACTION_CHAT_QUICK_REPLY";
    static final String KEY_REPLY_TEXT = "botheart_quick_reply_text";
    static final int NOTICE_ID = 748;
    private static final int OPEN_REQ = 749, REPLY_REQ = 750;
    private static final ExecutorService WORKER = Executors.newSingleThreadExecutor();

    static void createChannel(NotificationManager manager) {
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "对话新回复", NotificationManager.IMPORTANCE_DEFAULT));
    }

    static void cancelNotification(Context context) {
        var manager = context.getSystemService(NotificationManager.class);
        if (manager != null) manager.cancel(NOTICE_ID);
    }

    static void notifyReply(Context context, String userText, String replyText) {
        notifyState(context, userText, replyText, false);
    }

    private static void notifyState(Context context, String userText, String assistantText, boolean silent) {
        if (assistantText == null || assistantText.isBlank()) return;
        var manager = context.getSystemService(NotificationManager.class);
        if (manager == null) return;
        createChannel(manager);
        var channel = manager.getNotificationChannel(CHANNEL);
        if (!manager.areNotificationsEnabled() || channel == null || channel.getImportance() == NotificationManager.IMPORTANCE_NONE) {
            return;
        }
        Person me = new Person.Builder().setName("我").build();
        Person bot = new Person.Builder().setName("BotHeart").build();
        long now = System.currentTimeMillis();
        var style = new Notification.MessagingStyle(me);
        if (userText != null && !userText.isBlank()) {
            style.addMessage(truncate(userText, 240), now - 1000L, me);
        }
        style.addMessage(truncate(assistantText, 500), now, bot);

        var openIntent = new Intent(context, ComposeActivity.class)
                .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        var openPending = PendingIntent.getActivity(
                context, OPEN_REQ, openIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        var remoteInput = new RemoteInput.Builder(KEY_REPLY_TEXT).setLabel("回复 BotHeart…").build();
        var replyIntent = new Intent(context, ChatReplyReceiver.class).setAction(ACTION_QUICK_REPLY);
        var replyPending = PendingIntent.getBroadcast(
                context, REPLY_REQ, replyIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_MUTABLE);
        var replyAction = new Notification.Action.Builder(null, "回复", replyPending)
                .addRemoteInput(remoteInput)
                .setAllowGeneratedReplies(true)
                .build();

        var builder = new Notification.Builder(context, CHANNEL)
                .setSmallIcon(R.drawable.heartbeat)
                .setStyle(style)
                .setContentIntent(openPending)
                .setAutoCancel(true)
                .setOnlyAlertOnce(silent)
                .setCategory(Notification.CATEGORY_MESSAGE)
                .addAction(replyAction);
        try {
            manager.notify(NOTICE_ID, builder.build());
        } catch (SecurityException ignored) { }
    }

    private static String truncate(String text, int max) {
        String clean = text.trim();
        return clean.length() <= max ? clean : clean.substring(0, max) + "…";
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null || !ACTION_QUICK_REPLY.equals(intent.getAction())) return;
        Bundle results = RemoteInput.getResultsFromIntent(intent);
        if (results == null) return;
        CharSequence raw = results.getCharSequence(KEY_REPLY_TEXT);
        if (raw == null) return;
        String text = ChatSession.textOf(raw.toString());
        if (text.isEmpty() || text.startsWith("/")) return;

        Context app = context.getApplicationContext();
        PendingResult pending = goAsync();
        WORKER.execute(() -> {
            try {
                var connection = ChatConnection.load(app);
                if (connection == null) {
                    cancelNotification(app);
                    return;
                }
                notifyState(app, text, "正在等待回复…", true);
                var body = new JSONObject()
                        .put("text", text)
                        .put("request_id", UUID.randomUUID().toString());
                var response = connection.call("POST", "chat", body);
                String botReply = response.optString("reply", "").trim();
                notifyState(app, text, botReply.isEmpty() ? "消息已送达，打开 App 查看回复。" : botReply, false);
                ChatSession.notifyExternalMessage();
            } catch (Exception error) {
                notifyState(app, text, "发送失败，请打开 BotHeart 重试。", true);
            } finally {
                pending.finish();
            }
        });
    }
}
