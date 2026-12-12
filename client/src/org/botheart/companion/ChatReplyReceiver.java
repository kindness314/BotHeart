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
import android.net.Uri;
import android.os.Bundle;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONObject;

/** Handles Android notification shade direct quick-reply via RemoteInput, bound to pairing generation + scope. */
public final class ChatReplyReceiver extends BroadcastReceiver {
    static final String CHANNEL = "chat_reply";
    static final String ACTION_QUICK_REPLY = "org.botheart.companion.ACTION_CHAT_QUICK_REPLY";
    static final String KEY_REPLY_TEXT = "botheart_quick_reply_text";
    static final String EXTRA_SCOPE = "botheart_reply_scope";
    static final String EXTRA_PAIRING_GEN = "botheart_reply_pairing_gen";
    static final int NOTICE_ID = 748;
    private static final int OPEN_REQ = 749, REPLY_REQ_BASE = 750;
    private static final ExecutorService WORKER = Executors.newSingleThreadExecutor();

    static void createChannel(NotificationManager manager) {
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "对话新回复", NotificationManager.IMPORTANCE_DEFAULT));
    }

    static void cancelNotification(Context context) {
        var manager = context.getSystemService(NotificationManager.class);
        if (manager != null) manager.cancel(NOTICE_ID);
    }

    static void cancelNotificationAndPending(Context context) {
        synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
            cancelNotificationAndPendingLocked(context);
        }
    }

    static void cancelNotificationAndPendingLocked(Context context) {
        cancelNotification(context);
        var meta = context.getApplicationContext().getSharedPreferences("chat_pairing_meta", Context.MODE_PRIVATE);
        String lastGen = meta.getString("last_reply_gen", "");
        if (!lastGen.isEmpty()) {
            Intent oldIntent = buildReplyIntent(context.getApplicationContext(), lastGen, "");
            PendingIntent existing = PendingIntent.getBroadcast(
                    context.getApplicationContext(),
                    requestCodeForGen(lastGen),
                    oldIntent,
                    PendingIntent.FLAG_NO_CREATE | PendingIntent.FLAG_MUTABLE
            );
            if (existing != null) existing.cancel();
            meta.edit().remove("last_reply_gen").commit();
        }
    }

    private static int requestCodeForGen(String pairingGen) {
        return REPLY_REQ_BASE + Math.floorMod(pairingGen.hashCode(), 10_000);
    }

    static Intent buildReplyIntent(Context context, String pairingGen, String scope) {
        return new Intent(context, ChatReplyReceiver.class)
                .setAction(ACTION_QUICK_REPLY)
                .setData(Uri.parse("botheart-reply://pairing/" + pairingGen))
                .putExtra(EXTRA_PAIRING_GEN, pairingGen)
                .putExtra(EXTRA_SCOPE, scope);
    }

    static void notifyReply(Context context, String scope, String userText, String replyText) {
        String pairingGen = ChatConnection.activePairingGen(context);
        notifyState(context, pairingGen, scope, userText, replyText, false);
    }

    private static void notifyState(
            Context context, String pairingGen, String scope, String userText, String assistantText, boolean silent
    ) {
        if (assistantText == null || assistantText.isBlank()
                || scope == null || scope.isBlank()
                || pairingGen == null || pairingGen.isBlank()) return;
        // 与 ChatConnection.clear()/save() 共享串行边界，杜绝旧 worker 暂停后在解绑/重配完成之后复活旧通知（R4-02）
        synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
            if (!pairingGen.equals(ChatConnection.activePairingGen(context))) return;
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
                    .putExtra(CompanionWidgetProvider.SECTION_EXTRA, "chat")
                    .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
            var openPending = PendingIntent.getActivity(
                    context, OPEN_REQ, openIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

            var remoteInput = new RemoteInput.Builder(KEY_REPLY_TEXT).setLabel("回复 BotHeart…").build();
            var replyIntent = buildReplyIntent(context, pairingGen, scope);
            context.getApplicationContext()
                    .getSharedPreferences("chat_pairing_meta", Context.MODE_PRIVATE)
                    .edit().putString("last_reply_gen", pairingGen).commit();
            var replyPending = PendingIntent.getBroadcast(
                    context, requestCodeForGen(pairingGen), replyIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_MUTABLE);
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
    }

    private static String truncate(String text, int max) {
        String clean = text.trim();
        return clean.length() <= max ? clean : clean.substring(0, max) + "…";
    }

    static String formatQuickReplyOutcome(String requestId, JSONObject response) {
        var receipt = response.optJSONObject("receipt");
        String id = receipt != null ? receipt.optString("request_id") : response.has("receipt") ? "" : null;
        String status = receipt == null ? "" : receipt.optString("status");
        String reply = response.opt("reply") instanceof String s ? s.trim() : "";
        var outcome = ChatReceipt.resolve(requestId, id, status, !reply.isEmpty());
        return switch (outcome) {
            case COMPLETED, ACCEPTED -> reply.isEmpty() ? "消息已送达，打开 App 查看回复。" : reply;
            case REJECTED -> "服务暂未接收这条消息，请打开 BotHeart 重试。";
            case UNKNOWN, UNCONFIRMED -> "未收到服务端回执，请打开 App 核对后再决定是否重发。";
        };
    }

    private static boolean stillMatches(Context app, String expectedGen, String expectedScope) {
        if (!expectedGen.equals(ChatConnection.activePairingGen(app))) return false;
        try {
            var latestConn = ChatConnection.load(app);
            return latestConn != null && expectedScope.equals(latestConn.scope());
        } catch (Exception ignored) {
            return false;
        }
    }

    private static void cancelOnlyIfUnpaired(Context app) {
        synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
            if (ChatConnection.activePairingGen(app).isEmpty()) {
                cancelNotification(app);
            }
        }
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null || !ACTION_QUICK_REPLY.equals(intent.getAction())) return;
        String expectedGen = intent.getStringExtra(EXTRA_PAIRING_GEN);
        String expectedScope = intent.getStringExtra(EXTRA_SCOPE);
        if (expectedGen == null || expectedGen.isBlank() || expectedScope == null || expectedScope.isBlank()) {
            cancelOnlyIfUnpaired(context.getApplicationContext());
            return;
        }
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
                if (!stillMatches(app, expectedGen, expectedScope)) {
                    cancelOnlyIfUnpaired(app);
                    return;
                }
                var connection = ChatConnection.load(app);
                if (connection == null || !expectedScope.equals(connection.scope())
                        || !expectedGen.equals(ChatConnection.activePairingGen(app))) {
                    cancelOnlyIfUnpaired(app);
                    return;
                }
                notifyState(app, expectedGen, expectedScope, text, "正在等待回复…", true);
                String requestId = UUID.randomUUID().toString();
                var body = new JSONObject()
                        .put("text", text)
                        .put("request_id", requestId);
                var response = connection.call("POST", "chat", body);
                // Re-verify active pairing generation & scope after network call; never clobber a newer pairing's notice
                if (!stillMatches(app, expectedGen, expectedScope)) {
                    cancelOnlyIfUnpaired(app);
                    return;
                }
                String display = formatQuickReplyOutcome(requestId, response);
                notifyState(app, expectedGen, expectedScope, text, display, false);
                ChatSession.notifyExternalMessage();
            } catch (Exception error) {
                if (!stillMatches(app, expectedGen, expectedScope)) {
                    cancelOnlyIfUnpaired(app);
                    return;
                }
                String hint = (error instanceof ChatConnection.NotSent)
                        ? "网络不可用，消息未发送，请打开 BotHeart 重试。"
                        : "发送结果未明，请打开 BotHeart 刷新确认，避免重复发送。";
                notifyState(app, expectedGen, expectedScope, text, hint, true);
            } finally {
                pending.finish();
            }
        });
    }
}
