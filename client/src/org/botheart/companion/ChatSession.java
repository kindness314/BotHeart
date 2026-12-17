package org.botheart.companion;

import android.content.Context;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import java.io.File;
import java.io.IOException;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.Consumer;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONArray;
import org.json.JSONObject;

/** Keeps a single chat operation alive while Android recreates the UI. */
public final class ChatSession {
    private static final String DEFAULT_ORIGIN = "";
    static final int DEFAULT_TEXT_LIMIT = 3000;
    private static final String PAIRED = "已配对 · BotHeart 私聊";
    private static final String UNCONFIRMED = "未收到发送回执。请点击下方「核对发送结果」或顶部刷新。";
    private static final String CREDENTIAL_UNREADABLE = "暂时无法读取设备凭据，请重试。原授权可能仍有效，可在 QQ 撤销。";
    private static final int MAX_CACHED_LINES = 40;
    private static ChatSession instance;

    public record Line(String id, boolean mine, String text, List<ChatAttachment> attachments, boolean attachmentRemoved) {}
    public record SyncNotice(long ts, String source, String text) {}
    public record Pending(String id, String draft, List<ChatAttachment> attachments) {
        String text() { return textOf(draft); }
    }
    public record AttachmentStorage(long usedBytes, long sentBytes, long limitBytes) {}
    private record SavedChat(String scope, SharedPreferences preferences, Pending pending, List<ChatAttachment> staged,
                             String draft, boolean postStarted) {}
    private record Restored(String origin, ChatConnection connection, SavedChat saved, boolean corrupt, boolean unreadable) {}
    private record History(JSONObject response, ChatConnection identified, SavedChat saved) {}
    private record Posted(JSONObject response, List<ChatAttachment> attachments) {}
    private static final class UploadFailed extends IOException {
        UploadFailed(Exception cause) { super(cause); }
    }
    private static final class TrackingNotSaved extends IOException {}
    private static final class CancelledBeforeSend extends IOException {}

    private final Context context;
    private final SharedPreferences settings;
    private SharedPreferences conversation;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final java.util.concurrent.ExecutorService worker = Executors.newSingleThreadExecutor();
    private final java.util.concurrent.ExecutorService attachmentWorker = Executors.newSingleThreadExecutor();
    private final java.util.concurrent.ExecutorService historyWorker = Executors.newSingleThreadExecutor();
    private final Set<Runnable> observers = new HashSet<>();
    private boolean started;

    ChatConnection connection;
    StudyTask studyFromSend;
    String pairOrigin;
    String draft = "";
    String scope;
    String pairCode = "";
    String status = "";
    boolean busy, sending, openingAttachment, loadingOlder, silentRefreshing;
    boolean restoring = true, credentialUnreadable;
    long cachedAt;
    long lastSyncedAt;
    long lastPluginNoticeAt;
    String syncedEmotionLabel = "";
    List<SyncNotice> recentNotices = List.of();
    Pending pending;
    List<Line> rows = new ArrayList<>();
    List<ChatAttachment> staged = List.of();
    boolean supportsAttachments;
    boolean supportsAttachmentStorage;
    boolean supportsStreaming;
    Boolean supportsVoiceTranscription;
    String streamingText = "";
    String streamingStatus = "";
    boolean canStopStream;
    private volatile int sessionGeneration;
    private int performSeq;
    private volatile boolean foreground;
    private final AtomicReference<AtomicBoolean> activeStreamCancel = new AtomicReference<>(null);
    private final AtomicReference<HttpsURLConnection> activeStreamConn = new AtomicReference<>(null);
    int maxTextChars = DEFAULT_TEXT_LIMIT;
    String nextBefore;
    AttachmentStorage storage;

    // Accessed on the main thread by the chat Activity.
    static ChatSession get(Context context) {
        if (instance == null) instance = new ChatSession(context.getApplicationContext());
        return instance;
    }

    private ChatSession(Context context) {
        this.context = context;
        // Old drafts were keyed only by server address. Leave those files and preferences isolated.
        settings = context.getSharedPreferences("chat_state", Context.MODE_PRIVATE);
        pairOrigin = DEFAULT_ORIGIN;
    }

    void attach(Runnable observer) {
        observers.add(observer);
        observer.run();
        if (!started) {
            started = true;
            attachmentWorker.execute(() -> ChatAttachment.pruneViewerCache(context));
            restoreCredential();
        }
    }

    void detach(Runnable observer) { observers.remove(observer); }

    void setForeground(boolean active) {
        foreground = active;
        if (active) ChatReplyReceiver.cancelNotification(context);
    }

    static void notifyExternalMessage() {
        var current = instance;
        if (current != null) current.main.post(() -> current.refreshIfStale(0L));
    }

    static String applyStreamEvent(String current, String type, String text) {
        String base = current == null ? "" : current;
        String piece = text == null ? "" : text;
        if ("delta".equals(type)) return base + piece;
        if ("replace".equals(type)) return piece;
        return base;
    }

    void stopGenerating() {
        if (!sending || !canStopStream) return;
        var cancelFlag = activeStreamCancel.get();
        if (cancelFlag != null) cancelFlag.set(true);
        canStopStream = false;
        var conn = activeStreamConn.getAndSet(null);
        if (conn != null) {
            var killer = new Thread(() -> {
                try { conn.disconnect(); } catch (Exception ignored) { }
            }, "stream-cancel");
            killer.setDaemon(true);
            killer.start();
        }
        streamingStatus = "正在停止生成…";
        changed();
    }

    void retryCredential() {
        if (!busy && credentialUnreadable) restoreCredential();
    }

    private void restoreCredential() {
        restoring = true;
        perform("正在读取设备凭据…", () -> {
            ChatConnection loaded = null;
            boolean corrupt = false, unreadable = false;
            try {
                loaded = ChatConnection.load(context);
            } catch (ChatConnection.Corrupt invalid) {
                UsageReportJob.disable(context);
                UsageReportJob.prefs(context).edit().clear().apply();
                context.getSharedPreferences("calendar_cache", Context.MODE_PRIVATE).edit().clear().apply();
                context.getSharedPreferences("study_panel", Context.MODE_PRIVATE).edit().clear().apply();
                deleteTree(new java.io.File(context.getCacheDir(), "chat-viewers"));
                deleteTree(new java.io.File(context.getFilesDir(), "chat-drafts"));
                ChatConnection.clear(context);
                corrupt = true;
            } catch (Exception unavailable) {
                unreadable = true;
            }
            var origin = settings.getString("pair_origin", loaded == null ? DEFAULT_ORIGIN : loaded.origin());
            return new Restored(origin, loaded, loaded == null ? null : readChat(loaded), corrupt, unreadable);
        }, result -> {
            restoring = false;
            credentialUnreadable = result.unreadable();
            pairOrigin = result.origin();
            if (result.connection() != null) activate(result.connection(), result.saved());
            else if (result.unreadable()) status = CREDENTIAL_UNREADABLE;
            else if (result.corrupt()) status = "设备凭据无法读取，请重新配对。";
            else status = "";
        }, failure -> {
            restoring = false;
            credentialUnreadable = true;
            status = CREDENTIAL_UNREADABLE;
        });
    }

    private SavedChat readChat(ChatConnection current) throws Exception {
        String owner = current.scope();
        var prefs = context.getSharedPreferences("chat_conversation_" + owner, Context.MODE_PRIVATE);
        String requestId = prefs.getString("request_id", null);
        var saved = requestId == null ? null : new Pending(requestId, prefs.getString("request_draft", ""),
                ChatAttachment.readStored(prefs.getString("request_attachments", "[]")));
        var savedStaged = ChatAttachment.readStored(prefs.getString("staged_attachments", "[]"));
        var kept = new HashSet<String>();
        for (var item : savedStaged) kept.add(item.localName());
        if (saved != null) for (var item : saved.attachments()) kept.add(item.localName());
        var files = ChatAttachment.draftDirectory(context, owner).listFiles();
        if (files != null) for (var file : files) if (!kept.contains(file.getName())) file.delete();
        return new SavedChat(owner, prefs, saved, savedStaged, prefs.getString("draft", ""),
                prefs.getBoolean("request_post_started", true));
    }

    private void activate(ChatConnection current, SavedChat saved) {
        InstalledAppIndex.syncCapabilitiesAsync(context, current, false);
        refresh(installChat(current, saved, PAIRED));
    }

    private String installChat(ChatConnection current, SavedChat saved, String readyStatus) {
        connection = current;
        scope = saved.scope();
        conversation = saved.preferences();
        draft = saved.draft();
        staged = saved.staged();
        pending = saved.pending();
        loadCachedHistory();
        if (pending != null && !saved.postStarted()) {
            restorePendingDraft(pending, "附件发送已中断，消息已放回输入框。");
            return status;
        }
        return readyStatus;
    }

    private void loadCachedHistory() {
        if (conversation == null || !rows.isEmpty()) return;
        String raw = conversation.getString("cached_messages", null);
        long ts = conversation.getLong("cached_at", 0L);
        if (raw == null || raw.isEmpty()) return;
        try {
            var array = new JSONArray(raw);
            var restored = new ArrayList<Line>(array.length());
            for (int i = 0; i < array.length(); i++) {
                var item = array.optJSONObject(i);
                if (item != null) {
                    restored.add(new Line(
                            item.optString("id", "cached-" + i),
                            item.optBoolean("mine"),
                            item.optString("text"),
                            List.of(),
                            item.optBoolean("attachment_removed")));
                }
            }
            if (!restored.isEmpty()) {
                rows = restored;
                cachedAt = ts;
            }
        } catch (Exception ignored) { }
    }

    private void saveCachedHistory() {
        if (conversation == null) return;
        try {
            int start = Math.max(0, rows.size() - MAX_CACHED_LINES);
            var array = new JSONArray();
            for (int i = start; i < rows.size(); i++) {
                var line = rows.get(i);
                array.put(new JSONObject()
                        .put("id", line.id())
                        .put("mine", line.mine())
                        .put("text", line.text())
                        .put("attachment_removed", line.attachmentRemoved()));
            }
            long now = System.currentTimeMillis();
            cachedAt = now;
            conversation.edit()
                    .putString("cached_messages", array.toString())
                    .putLong("cached_at", now)
                    .apply();
        } catch (Exception ignored) { }
    }

    boolean saveOrigin(String origin) {
        if (restoring) return false;
        if (!settings.edit().putString("pair_origin", origin).commit()) return false;
        pairOrigin = origin;
        return true;
    }

    void pair() {
        if (busy || restoring || connection != null) return;
        String code = pairCode.strip();
        if (code.isEmpty()) {
            status = "请先输入 QQ 发来的配对码。";
            changed();
            return;
        }
        var endpoint = new ChatConnection(pairOrigin, "");
        perform("正在配对…", () -> {
            var response = endpoint.call("POST", "pair", new JSONObject().put("code", code));
            var paired = new ChatConnection(endpoint.origin(), response.getString("token"), response.optString("chat_identity", ""));
            try {
                var saved = readChat(paired);
                paired.save(context);
                return new Restored(paired.origin(), paired, saved, false, false);
            } catch (Exception failure) {
                try { paired.call("DELETE", "device", null); } catch (Exception ignored) { }
                throw failure;
            }
        }, paired -> {
            credentialUnreadable = false;
            pairCode = "";
            activate(paired.connection(), paired.saved());
        }, error -> status = switch (codeOf(error)) {
            case 401 -> "配对码无效、已过期或已使用，请在 QQ 重新申请。";
            case 429 -> "配对尝试过多，请稍后再试。";
            default -> "无法完成配对。请检查网络和服务地址后重试。";
        });
    }

    boolean canCheckPending() {
        return pending != null && connection != null;
    }

    void refresh() { refresh(PAIRED); }

    private void refresh(String readyStatus) { readHistory(null, readyStatus); }

    void refreshIfStale(long maxAgeMs) {
        if (connection == null || busy || sending || restoring || silentRefreshing) return;
        if (pending != null) {
            refresh();
            return;
        }
        long now = System.currentTimeMillis();
        if (lastSyncedAt > 0L && now - lastSyncedAt < maxAgeMs) return;
        var current = connection;
        silentRefreshing = true;
        historyWorker.execute(() -> {
            try {
                var response = current.messages(null, null);
                main.post(() -> {
                    silentRefreshing = false;
                    if (current != connection || busy || sending || pending != null) return;
                    String identity = response.opt("chat_identity") instanceof String value ? value : "";
                    if (!current.identity().isEmpty() && !identity.isEmpty() && !current.identity().equals(identity)) {
                        authorizationLost();
                        changed();
                        return;
                    }
                    var history = response.optJSONArray("messages");
                    if (history == null) return;
                    var page = new ArrayList<Line>(history.length());
                    for (int index = 0; index < history.length(); index++) {
                        var row = history.optJSONObject(index);
                        if (row != null) page.add(new Line(row.optString("id", "legacy-" + index),
                                "user".equals(row.optString("role")), row.optString("content"),
                                ChatAttachment.read(row.optJSONArray("attachments"), false), row.optBoolean("attachment_removed")));
                    }
                    var merged = mergeLatestPage(rows, page);
                    boolean hadOlderHistory = merged.size() > page.size();
                    boolean rowsChanged = !merged.equals(rows);
                    if (rowsChanged) {
                        rows = merged;
                        if (!hadOlderHistory) {
                            nextBefore = response.opt("next_before") instanceof String cursor && !cursor.isEmpty() ? cursor : null;
                        }
                        saveCachedHistory();
                    }
                    supportsAttachments = response.optBoolean("supports_attachments");
                    supportsAttachmentStorage = response.optBoolean("supports_attachment_storage");
                    supportsStreaming = response.optBoolean("supports_streaming");
                    supportsVoiceTranscription = response.opt("supports_voice_transcription") instanceof Boolean enabled ? enabled : null;
                    maxTextChars = Math.max(1, Math.min(4000, response.optInt("max_text_chars", DEFAULT_TEXT_LIMIT)));
                    applySyncState(response);
                    changed();
                });
            } catch (Exception error) {
                main.post(() -> {
                    silentRefreshing = false;
                    if (current != connection) return;
                    if (codeOf(error) == 401) {
                        authorizationLost();
                        changed();
                    }
                });
            }
        });
    }

    private void applySyncState(JSONObject response) {
        lastSyncedAt = System.currentTimeMillis();
        var sync = response.optJSONObject("sync_state");
        if (sync == null) return;
        String label = sync.optString("emotion_label", "");
        if (!label.isEmpty()) syncedEmotionLabel = label;
        long noticeAt = sync.optLong("last_plugin_notice_at", 0L);
        if (noticeAt > 0L) lastPluginNoticeAt = noticeAt;
        var arr = sync.optJSONArray("recent_notices");
        if (arr != null) {
            var parsed = new ArrayList<SyncNotice>(arr.length());
            for (int i = 0; i < arr.length(); i++) {
                var item = arr.optJSONObject(i);
                if (item != null) {
                    String text = item.optString("text", "").trim();
                    if (!text.isEmpty()) {
                        parsed.add(new SyncNotice(
                                item.optLong("ts", 0L),
                                item.optString("source", "插件"),
                                text));
                    }
                }
            }
            recentNotices = List.copyOf(parsed);
        }
        String topNotice = recentNotices.isEmpty() ? "" : recentNotices.get(0).text();
        settings.edit()
                .putString("widget_emotion", syncedEmotionLabel)
                .putString("widget_notice", topNotice)
                .putString("widget_scope", scope == null ? "" : scope)
                .putString("widget_gen", ChatConnection.activePairingGen(context))
                .apply();
        CompanionWidgetProvider.requestUpdate(context);
    }

    void loadOlder() {
        if (nextBefore == null || loadingOlder || connection == null || (busy && !sending)) return;
        var current = connection;
        var cursor = nextBefore;
        loadingOlder = true;
        changed();
        historyWorker.execute(() -> {
            try {
                var response = current.messages(null, cursor);
                main.post(() -> {
                    loadingOlder = false;
                    if (current != connection) {
                        changed();
                        return;
                    }
                    String identity = response.opt("chat_identity") instanceof String value ? value : "";
                    if (!current.identity().isEmpty() && !identity.isEmpty() && !current.identity().equals(identity)) {
                        authorizationLost();
                        changed();
                        return;
                    }
                    var history = response.optJSONArray("messages");
                    if (history == null) {
                        if (!sending) status = pendingStatus("无法读取更早的消息，请重试。");
                        changed();
                        return;
                    }
                    var page = new ArrayList<Line>(history.length());
                    for (int index = 0; index < history.length(); index++) {
                        var row = history.optJSONObject(index);
                        if (row != null) page.add(new Line(row.optString("id", "legacy-" + index),
                                "user".equals(row.optString("role")), row.optString("content"),
                                ChatAttachment.read(row.optJSONArray("attachments"), false), row.optBoolean("attachment_removed")));
                    }
                    rows = prependDeduplicated(rows, page);
                    nextBefore = response.opt("next_before") instanceof String next && !next.isEmpty() ? next : null;
                    changed();
                });
            } catch (Exception error) {
                main.post(() -> {
                    loadingOlder = false;
                    if (current != connection) {
                        changed();
                        return;
                    }
                    if (codeOf(error) == 401) authorizationLost();
                    else if (!sending) status = pendingStatus("无法读取更早的消息，请重试。");
                    changed();
                });
            }
        });
    }

    private void readHistory(String before, String readyStatus) {
        if (busy || connection == null) return;
        var current = connection;
        var checking = before == null && canCheckPending() ? pending : null;
        // An old credential can learn its chat identity from an authenticated server response.
        // Keep existing token-scoped state associated with that credential until it is resolved.
        boolean identify = before == null && current.identity().isEmpty() && pending == null && staged.isEmpty() && draft.isEmpty();
        perform(before == null ? "正在读取对话…" : "正在读取更早的消息…", () -> {
            var response = current.messages(checking == null ? null : checking.id(), before);
            if (identify && response.opt("chat_identity") instanceof String identity && !identity.isEmpty()
                    && response.optJSONArray("messages") != null) {
                var identified = new ChatConnection(current.origin(), current.token(), identity);
                var saved = readChat(identified);
                return new History(response, identified, saved);
            }
            return new History(response, null, null);
        }, result -> {
            var response = result.response();
            String identity = response.opt("chat_identity") instanceof String value ? value : "";
            if (!current.identity().isEmpty() && !identity.isEmpty() && !current.identity().equals(identity)) {
                authorizationLost();
                return;
            }
            var history = response.optJSONArray("messages");
            if (history == null) {
                status = pendingStatus("无法读取对话，保留当前内容。");
                return;
            }
            String updatedStatus = readyStatus;
            if (result.identified() != null) {
                if (current != connection) return;
                try {
                    result.identified().save(context);
                } catch (Exception saveFailure) {
                    status = pendingStatus("对话身份升级保存失败，已保留当前连接。");
                    return;
                }
                updatedStatus = installChat(result.identified(), result.saved(), readyStatus);
                if (pending != null) {
                    refresh(updatedStatus);
                    return;
                }
            }
            var page = new ArrayList<Line>(history.length());
            for (int index = 0; index < history.length(); index++) {
                var row = history.optJSONObject(index);
                if (row != null) page.add(new Line(row.optString("id", "legacy-" + index),
                        "user".equals(row.optString("role")), row.optString("content"),
                        ChatAttachment.read(row.optJSONArray("attachments"), false), row.optBoolean("attachment_removed")));
            }
            if (before == null) {
                rows = page;
                applySyncState(response);
            } else {
                rows = prependDeduplicated(rows, page);
            }
            saveCachedHistory();
            nextBefore = response.opt("next_before") instanceof String cursor && !cursor.isEmpty() ? cursor : null;
            supportsAttachments = response.optBoolean("supports_attachments");
            supportsAttachmentStorage = response.optBoolean("supports_attachment_storage");
            supportsStreaming = response.optBoolean("supports_streaming");
            supportsVoiceTranscription = response.opt("supports_voice_transcription") instanceof Boolean enabled ? enabled : null;
            maxTextChars = Math.max(1, Math.min(4000, response.optInt("max_text_chars", DEFAULT_TEXT_LIMIT)));
            if (checking == null) {
                status = pendingStatus(updatedStatus);
            } else if (resolve(checking, response, false) == ChatReceipt.UNCONFIRMED) {
                status = response.has("receipt") ? "服务端暂未确认上一条消息。请稍后刷新对话。"
                        : "服务未返回该消息的回执，发送结果仍待确认。";
            }
        }, error -> {
            if (codeOf(error) == 401) authorizationLost();
            else status = pendingStatus(before == null ? "无法刷新对话，保留当前内容。" : "无法读取更早的消息，请重试。");
        });
    }

    static String textOf(String value) {
        int start = 0, end = value.length();
        while (start < end && isChatWhitespace(value.charAt(start))) start++;
        while (start < end && isChatWhitespace(value.charAt(end - 1))) end--;
        return value.substring(start, end);
    }

    private static boolean isChatWhitespace(char value) {
        return Character.isWhitespace(value) || Character.isSpaceChar(value) || value == '\u0085';
    }

    void updateDraft(String value) {
        if (conversation == null || busy || pending != null) return;
        draft = value;
        conversation.edit().putString("draft", value).apply();
    }

    boolean canStageAttachment() {
        return !busy && pending == null && connection != null && supportsAttachments && staged.size() < ChatAttachment.MAX_COUNT;
    }

    void pickAttachment(String owner, Uri uri) {
        if (!canStageAttachment() || !owner.equals(scope)) return;
        final int gen = sessionGeneration;
        perform("正在读取附件…", () -> {
            ChatAttachment item = ChatAttachment.pick(context, owner, uri);
            synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
                if (gen != sessionGeneration) {
                    item.deleteLocal(context, owner);
                    throw new CancelledBeforeSend();
                }
            }
            return item;
        }, item -> {
            if (gen != sessionGeneration) {
                item.deleteLocal(context, owner);
                return;
            }
            stageAttachment(owner, item);
        }, error -> {
            if (error instanceof CancelledBeforeSend) return;
            status = error instanceof ChatAttachment.Invalid invalid ? invalid.getMessage() : "无法读取此附件。";
        });
    }

    void stageAttachment(String owner, ChatAttachment attachment) {
        if (!canStageAttachment() || !owner.equals(scope)) {
            attachment.deleteLocal(context, owner);
            return;
        }
        var updated = new ArrayList<>(staged);
        updated.add(attachment);
        if (saveStaged(updated)) status = PAIRED;
        else attachment.deleteLocal(context, owner);
        changed();
    }

    void removeAttachment(ChatAttachment attachment) {
        if (busy || pending != null) return;
        var updated = new ArrayList<>(staged);
        if (!updated.remove(attachment)) return;
        if (saveStaged(updated)) attachment.deleteLocal(context, scope);
        changed();
    }

    private boolean saveStaged(List<ChatAttachment> attachments) {
        try {
            if (conversation.edit().putString("staged_attachments", ChatAttachment.serialize(attachments).toString())
                    .putString("draft", draft).commit()) {
                staged = List.copyOf(attachments);
                return true;
            }
        } catch (org.json.JSONException invalid) { }
        status = "无法保存附件，请重试。";
        return false;
    }

    void openAttachment(ChatAttachment attachment, Consumer<File> open) {
        openAttachment(attachment, open, null);
    }

    void openAttachment(ChatAttachment attachment, Consumer<File> open, Runnable onError) {
        boolean sent = rows.stream().anyMatch(line -> line.attachments().contains(attachment));
        boolean picked = staged.contains(attachment) || (pending != null && pending.attachments().contains(attachment));
        // 局部锁：发送消息期间仍允许打开/预览附件与听语音，不被长耗时发送冻结
        if (openingAttachment || restoring || connection == null || (!sent && !picked)) {
            if (onError != null) onError.run();
            return;
        }
        var current = connection;
        String owner = scope;
        final int gen = sessionGeneration;
        openingAttachment = true;
        changed();
        attachmentWorker.execute(() -> {
            try {
                File file = attachment.viewerFile(context, owner, current);
                synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
                    if (gen != sessionGeneration) {
                        deleteTree(file);
                        main.post(() -> {
                            openingAttachment = false;
                            if (onError != null) onError.run();
                            changed();
                        });
                        return;
                    }
                }
                main.post(() -> {
                    openingAttachment = false;
                    if (gen == sessionGeneration && connection == current) {
                        open.accept(file);
                    } else {
                        deleteTree(file);
                        if (onError != null) onError.run();
                    }
                    changed();
                });
            } catch (Exception error) {
                main.post(() -> {
                    openingAttachment = false;
                    if (connection == current) {
                        if (codeOf(error) == 401) authorizationLost();
                        else if (sent && codeOf(error) == 404) {
                            forgetRemoteAttachment(attachment);
                            status = "此附件已无法下载。";
                        } else if (!sending) {
                            status = "无法打开附件，请重试。";
                        }
                    }
                    if (onError != null) onError.run();
                    changed();
                });
            }
        });
    }

    void loadStorage() { changeStorage(false); }

    void clearSentAttachments() { changeStorage(true); }

    private void changeStorage(boolean clear) {
        if (busy || connection == null || !supportsAttachmentStorage) return;
        var current = connection;
        perform(clear ? "正在清理已发送的附件…" : "正在读取附件用量…",
                () -> current.call(clear ? "DELETE" : "GET", "attachments/storage", null), response -> {
                    storage = new AttachmentStorage(response.optLong("used_bytes"), response.optLong("sent_bytes"),
                            response.optLong("limit_bytes"));
                    if (clear) removeRemoteAttachments(null);
                    status = pendingStatus(clear ? "已清理已发送的附件原件。" : PAIRED);
                }, error -> {
                    if (codeOf(error) == 401) authorizationLost();
                    else status = clear ? "无法确认是否已清理。请刷新附件用量和对话。" : "无法读取附件用量。";
                });
    }

    void deleteSentAttachment(ChatAttachment attachment) {
        if (busy || connection == null || !supportsAttachmentStorage || attachment.id().isEmpty()
                || rows.stream().noneMatch(line -> line.attachments().contains(attachment))) return;
        var current = connection;
        perform("正在删除附件原件…", () -> current.call("DELETE", "attachments/" + attachment.id(), null), unused -> {
            forgetRemoteAttachment(attachment);
            status = pendingStatus("附件原件已删除。");
        }, error -> {
            if (codeOf(error) == 401) authorizationLost();
            else if (codeOf(error) == 404) {
                forgetRemoteAttachment(attachment);
                status = pendingStatus("此附件已无法下载。");
            } else status = "无法确认是否已删除附件，请刷新对话。";
        });
    }

    private void forgetRemoteAttachment(ChatAttachment attachment) {
        storage = null;
        removeRemoteAttachments(attachment.id());
    }

    private void removeRemoteAttachments(String id) {
        rows.replaceAll(line -> {
            if (line.attachments().isEmpty()) return line;
            var remaining = id == null ? List.<ChatAttachment>of() : line.attachments().stream()
                    .filter(item -> !id.equals(item.id())).toList();
            return remaining.size() == line.attachments().size() ? line
                    : new Line(line.id(), line.mine(), line.text(), remaining, true);
        });
    }

    void send() {
        String text = textOf(draft);
        if (busy || pending != null || connection == null || (text.isEmpty() && staged.isEmpty())
                || (!staged.isEmpty() && !supportsAttachments)) return;
        if (draft.codePointCount(0, draft.length()) > maxTextChars) {
            status = "消息不得超过 " + maxTextChars + " 个字符。";
            changed();
            return;
        }
        var current = connection;
        final var conv = conversation;
        final int gen = sessionGeneration;
        String owner = scope;
        boolean canDeleteUploads = supportsAttachmentStorage;
        boolean useStream = supportsStreaming;
        var sent = new Pending(UUID.randomUUID().toString(), draft, staged);
        pending = sent;
        draft = "";
        staged = List.of();
        sending = true;
        canStopStream = useStream;
        streamingText = "";
        streamingStatus = "";
        final var cancelFlag = new AtomicBoolean(false);
        activeStreamCancel.set(cancelFlag);
        activeStreamConn.set(null);
        perform("正在等待 BotHeart 回复…", () -> {
            savePending(conv, gen, sent, sent.attachments().isEmpty());
            var uploaded = new ArrayList<ChatAttachment>(sent.attachments().size());
            var body = new JSONObject()
                    .put("text", sent.draft())
                    .put("request_id", sent.id())
                    .put("supports_phone_actions", useStream);
            if (!sent.attachments().isEmpty()) {
                var ids = new JSONArray();
                try {
                    for (var attachment : sent.attachments()) {
                        if (cancelFlag.get()) throw new CancelledBeforeSend();
                        var item = attachment.upload(context, owner, current);
                        uploaded.add(item);
                        ids.put(item.id());
                    }
                    if (cancelFlag.get()) throw new CancelledBeforeSend();
                    body.put("attachments", ids);
                    savePending(conv, gen, new Pending(sent.id(), sent.draft(), uploaded), true);
                } catch (Exception failure) {
                    if (canDeleteUploads) discardUploads(current, uploaded);
                    if (failure instanceof TrackingNotSaved || failure instanceof CancelledBeforeSend) throw failure;
                    throw new UploadFailed(failure);
                }
            }
            if (cancelFlag.get()) {
                if (canDeleteUploads) discardUploads(current, uploaded);
                throw new CancelledBeforeSend();
            }
            JSONObject response;
            try {
                if (useStream) {
                    try {
                        response = current.callStream("chat/stream", body, event -> {
                            String type = event.optString("type", "");
                            String piece = event.optString("text", "");
                            if ("device_action".equals(type)) {
                                JSONObject actionObj = event.optJSONObject("action");
                                if (actionObj != null) {
                                    String rid = actionObj.optString("request_id", "");
                                    boolean requiresConfirm = actionObj.optBoolean("requires_confirm", false);
                                    String summary = actionObj.optString("summary", "执行手机操作");
                                    main.post(() -> {
                                        if (gen != sessionGeneration || connection != current || cancelFlag.get()) return;
                                        if (requiresConfirm) {
                                            streamingStatus = "高风险操作需在语音浮层确认";
                                            changed();
                                            PhoneActionExecutor.postResultAsync(current, rid,
                                                    new PhoneActionExecutor.Result(false,
                                                            "拨号/短信需要主人点击确认，请唤起「心」语音浮层后再试。", null));
                                            return;
                                        }
                                        streamingStatus = "正在执行：" + summary + "…";
                                        changed();
                                        PhoneActionExecutor.Result res = PhoneActionExecutor.execute(context, actionObj);
                                        streamingStatus = (res.ok() ? "✓ " : "✕ ") + res.message();
                                        changed();
                                        PhoneActionExecutor.postResultAsync(current, rid, res);
                                    });
                                }
                                return;
                            }
                            main.post(() -> {
                                if (gen != sessionGeneration || connection != current || !sending || cancelFlag.get()) return;
                                if ("delta".equals(type) || "preview".equals(type) || "replace".equals(type)) {
                                    streamingText = applyStreamEvent(streamingText, "preview".equals(type) ? "delta" : type, piece);
                                    streamingStatus = "";
                                    changed();
                                } else if ("status".equals(type)) {
                                    streamingStatus = piece;
                                    changed();
                                }
                            });
                        }, cancelFlag, activeStreamConn::set);
                    } catch (ChatConnection.Failure failure) {
                        if (failure.code == 404 && !cancelFlag.get()) {
                            main.post(() -> {
                                if (gen == sessionGeneration && connection == current) {
                                    canStopStream = false;
                                    changed();
                                }
                            });
                            body.put("supports_phone_actions", false);
                            response = current.call("POST", "chat", body);
                        } else {
                            throw failure;
                        }
                    }
                } else {
                    response = current.call("POST", "chat", body);
                }
            } catch (Exception failure) {
                if (canDeleteUploads && (failure instanceof ChatConnection.NotSent
                        || failure instanceof ChatConnection.StreamCancelledBeforeSend
                        || explicitlyRejected(failure))) {
                    discardUploads(current, uploaded);
                }
                throw failure;
            }
            if (canDeleteUploads && !uploaded.isEmpty()) {
                var receipt = response.optJSONObject("receipt");
                if (receipt != null && sent.id().equals(receipt.optString("request_id"))
                        && "rejected".equals(receipt.optString("status"))) discardUploads(current, uploaded);
            }
            return new Posted(response, uploaded);
        }, posted -> {
            canStopStream = false;
            streamingText = "";
            streamingStatus = "";
            activeStreamCancel.compareAndSet(cancelFlag, null);
            activeStreamConn.set(null);
            if (gen != sessionGeneration || connection != current || conversation == null
                    || pending == null || !sent.id().equals(pending.id())) return;
            var response = posted.response();
            var outcome = resolve(pending, response, true);
            if (outcome == ChatReceipt.UNCONFIRMED) status = UNCONFIRMED;
            else if (pending == null && (outcome == ChatReceipt.ACCEPTED || outcome == ChatReceipt.COMPLETED)) {
                studyFromSend = StudyTask.parse(response.optJSONObject("study"));
                var attachments = ChatAttachment.read(response.optJSONArray("attachments"), false);
                if (attachments.isEmpty()) attachments = posted.attachments().stream().map(ChatAttachment::remoteOnly).toList();
                rows.add(new Line("sent-" + sent.id(), true, sent.text(), attachments, false));
                String replyText = response.opt("reply") instanceof String reply && !reply.isBlank() ? reply : "";
                String errorDetail = response.optString("error_detail", "").trim();
                if (!replyText.isEmpty()) {
                    rows.add(new Line("reply-" + sent.id(), false, replyText, List.of(), false));
                    if (!foreground) {
                        ChatReplyReceiver.notifyReply(context, current.scope(), sent.text(), replyText);
                    }
                } else if (!errorDetail.isEmpty()) {
                    status = errorDetail;
                }
                var stickers = ChatAttachment.read(response.optJSONArray("reply_attachments"), false);
                if (!stickers.isEmpty()) rows.add(new Line("stickers-" + sent.id(), false, "", stickers, false));
                lastSyncedAt = System.currentTimeMillis();
                saveCachedHistory();
            }
        }, error -> {
            canStopStream = false;
            streamingText = "";
            streamingStatus = "";
            activeStreamCancel.compareAndSet(cancelFlag, null);
            activeStreamConn.set(null);
            if (gen != sessionGeneration || connection != current || conversation == null) return;
            int code = codeOf(error);
            if (error instanceof CancelledBeforeSend || error instanceof ChatConnection.StreamCancelledBeforeSend) {
                restorePendingDraft(sent, "已取消发送，消息已放回输入框。");
            } else if (error instanceof ChatConnection.StreamCancelled) {
                status = "已停止生成，正在同步对话…";
                main.post(() -> {
                    if (gen == sessionGeneration && connection == current) refresh("已停止生成");
                });
            } else if (error instanceof TrackingNotSaved) {
                restorePendingDraft(sent, "无法保存发送记录，消息尚未发送。请重试。");
            } else if (error instanceof UploadFailed upload) {
                var cause = (Exception) upload.getCause();
                int uploadCode = codeOf(cause);
                String message = switch (uploadCode) {
                    case 413 -> hasReason(cause, "attachment_storage_full")
                            ? "附件空间已满，请在「更多操作」中清理附件。" : "单个附件不能超过 12 MiB。";
                    case 415, 422 -> "服务无法接收此附件。请移除该附件或换一个文件。";
                    default -> "附件上传失败，消息已放回输入框。请重试。";
                };
                restorePendingDraft(sent, message);
                if (uploadCode == 401) authorizationLost();
            } else if (code == 401) authorizationLost();
            else if (error instanceof ChatConnection.NotSent) {
                restorePendingDraft(sent, "无法连接服务，消息未发送，已放回输入框。");
            } else if (explicitlyRejected(error)) {
                restorePendingDraft(sent, "服务拒绝了这条消息。请检查正文和附件后再发送。");
            } else {
                status = UNCONFIRMED;
            }
        });
    }

    private static void discardUploads(ChatConnection current, List<ChatAttachment> uploads) {
        // These uploads were never accepted. The server also expires abandoned uploads.
        for (var item : uploads) {
            try { current.call("DELETE", "attachments/" + item.id(), null); }
            catch (Exception error) { if (codeOf(error) != 404) return; }
        }
    }

    private void savePending(SharedPreferences targetConv, int expectedGen, Pending sent, boolean postStarted) throws Exception {
        // Save the draft and request ID before any transmission. Record entry into POST separately from uploads.
        synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
            if (targetConv == null || expectedGen != sessionGeneration) throw new CancelledBeforeSend();
            if (!targetConv.edit().putString("request_id", sent.id()).putString("request_draft", sent.draft())
                    .putString("request_attachments", ChatAttachment.serialize(sent.attachments()).toString())
                    .putBoolean("request_post_started", postStarted).remove("staged_attachments").remove("draft").commit()) {
                throw new TrackingNotSaved();
            }
        }
    }

    private ChatReceipt resolve(Pending sent, JSONObject response, boolean posted) {
        if (sent == null || conversation == null) return ChatReceipt.UNCONFIRMED;
        var receipt = response.optJSONObject("receipt");
        String id = receipt != null ? receipt.optString("request_id") : response.has("receipt") ? "" : null;
        var outcome = ChatReceipt.resolve(sent.id(), id, receipt == null ? "" : receipt.optString("status"),
                posted && response.opt("reply") instanceof String);
        switch (outcome) {
            case ACCEPTED, COMPLETED -> {
                if (clearPending()) {
                    for (var attachment : sent.attachments()) attachment.deleteLocal(context, scope);
                    status = outcome == ChatReceipt.COMPLETED ? "消息已送达" : "服务端已收到上一条消息，可刷新查看回复。";
                }
            }
            case REJECTED -> restorePendingDraft(sent, "服务暂未接收这条消息。请稍后再发送。");
            case UNKNOWN -> status = "找不到这条消息的回执，可能已过期。发送结果仍待确认。";
            case UNCONFIRMED -> { }
        }
        return outcome;
    }

    private void restorePendingDraft(Pending sent, String message) {
        var restored = sent.attachments().stream().map(ChatAttachment::localOnly).toList();
        try {
            String recovered = draft.isBlank() ? sent.draft() : draft;
            var update = clearPendingFields().putString("staged_attachments", ChatAttachment.serialize(restored).toString())
                    .putString("draft", recovered);
            if (update.commit()) {
                pending = null;
                draft = recovered;
                staged = restored;
                status = message;
                return;
            }
        } catch (org.json.JSONException invalid) { }
        status = "无法保存核对结果，请重试。";
    }

    private boolean clearPending() {
        if (!clearPendingFields().commit()) {
            status = "无法保存核对结果，请重试。";
            return false;
        }
        pending = null;
        return true;
    }

    private SharedPreferences.Editor clearPendingFields() {
        return conversation.edit().remove("request_id").remove("request_draft")
                .remove("request_attachments").remove("request_post_started");
    }

    void dismissPending() {
        if (busy || !canCheckPending()) return;
        restorePendingDraft(pending, "已结束核对。请确认上一条消息未送达后再发送草稿。");
        changed();
    }

    void revoke() {
        if (busy || connection == null) return;
        var current = connection;
        perform("正在解除配对…", () -> current.call("DELETE", "device", null), unused -> {
            unpair();
            status = "已解除本机配对。";
        }, error -> {
            switch (codeOf(error)) {
                case 401 -> authorizationLost();
                case 429 -> status = "解除配对请求受限，本机仍已配对。请稍后重试。";
                default -> status = "无法确认是否已解除配对。请重试解除配对，或刷新对话检查授权。";
            }
        });
    }

    private void authorizationLost() {
        unpair();
        status = "设备授权已失效，请重新配对。";
    }

    private static void deleteTree(java.io.File target) {
        if (target == null || !target.exists()) return;
        java.io.File[] children = target.listFiles();
        if (children != null) {
            for (java.io.File child : children) deleteTree(child);
        }
        target.delete();
    }

    static List<Line> prependDeduplicated(List<Line> existing, List<Line> olderPage) {
        var seen = new HashSet<String>((existing == null ? 0 : existing.size()) + (olderPage == null ? 0 : olderPage.size()));
        var result = new ArrayList<Line>((existing == null ? 0 : existing.size()) + (olderPage == null ? 0 : olderPage.size()));
        if (olderPage != null) {
            for (var line : olderPage) {
                if (seen.add(line.id())) result.add(line);
            }
        }
        if (existing != null) {
            for (var line : existing) {
                if (seen.add(line.id())) result.add(line);
            }
        }
        return result;
    }

    static List<Line> mergeLatestPage(List<Line> existing, List<Line> latestPage) {
        if (existing == null || existing.isEmpty()) return new ArrayList<>(latestPage);
        if (latestPage == null || latestPage.isEmpty()) return new ArrayList<>(latestPage);
        var pageIds = new HashSet<String>(latestPage.size());
        for (var line : latestPage) pageIds.add(line.id());
        // Preserve already-loaded older prefix before the earliest overlapping message in latestPage.
        int firstOverlap = -1;
        for (int i = 0; i < existing.size(); i++) {
            if (pageIds.contains(existing.get(i).id())) {
                firstOverlap = i;
                break;
            }
        }
        if (firstOverlap <= 0) return new ArrayList<>(latestPage);
        var merged = new ArrayList<Line>(firstOverlap + latestPage.size());
        for (int i = 0; i < firstOverlap; i++) merged.add(existing.get(i));
        merged.addAll(latestPage);
        return merged;
    }

    private void unpair() {
        String previousScope = scope;
        SharedPreferences previousConv = conversation;
        java.io.File trashViewers = null;
        java.io.File trashDrafts = null;
        synchronized (ChatConnection.PAIRING_NOTIFY_LOCK) {
            long gen = ++sessionGeneration;
            performSeq++;
            if (previousConv != null) {
                previousConv.edit().clear().apply();
            } else if (previousScope != null && !previousScope.isEmpty()) {
                context.getSharedPreferences("chat_conversation_" + previousScope, Context.MODE_PRIVATE).edit().clear().apply();
            }
            // 主线程 O(1) 原子重命名隔离旧目录，递归删除下沉至后台线程避免主线程磁盘 I/O 卡顿（A-08）
            // 使用随机 UUID 防止进程重启后 sessionGeneration 归零冲突；重命名失败时不交由后台删活路径防越代误删
            String trashTag = java.util.UUID.randomUUID().toString();
            java.io.File viewers = new java.io.File(context.getCacheDir(), "chat-viewers");
            if (viewers.exists()) {
                java.io.File candidate = new java.io.File(context.getCacheDir(), "chat-viewers-trash-" + trashTag);
                if (viewers.renameTo(candidate)) {
                    trashViewers = candidate;
                }
            }
            java.io.File drafts = new java.io.File(context.getFilesDir(), "chat-drafts");
            if (drafts.exists()) {
                java.io.File candidate = new java.io.File(context.getFilesDir(), "chat-drafts-trash-" + trashTag);
                if (drafts.renameTo(candidate)) {
                    trashDrafts = candidate;
                }
            }
            ChatConnection.clear(context);
        }
        final java.io.File bgViewers = trashViewers;
        final java.io.File bgDrafts = trashDrafts;
        if (bgViewers != null || bgDrafts != null) {
            worker.execute(() -> {
                deleteTree(bgViewers);
                deleteTree(bgDrafts);
                AssistantVoiceController.cleanTtsCache(context);
            });
        } else {
            worker.execute(() -> AssistantVoiceController.cleanTtsCache(context));
        }
        busy = false;
        sending = false;
        silentRefreshing = false;
        var cancelFlag = activeStreamCancel.getAndSet(null);
        if (cancelFlag != null) cancelFlag.set(true);
        canStopStream = false;
        var activeConn = activeStreamConn.getAndSet(null);
        if (activeConn != null) {
            var killer = new Thread(() -> {
                try { activeConn.disconnect(); } catch (Exception ignored) { }
            }, "unpair-stream-close");
            killer.setDaemon(true);
            killer.start();
        }
        settings.edit()
                .remove("widget_emotion")
                .remove("widget_notice")
                .remove("widget_scope")
                .commit();
        context.getSharedPreferences("calendar_cache", Context.MODE_PRIVATE).edit().clear().apply();
        UsageReportJob.disable(context);
        UsageReportJob.prefs(context).edit().clear().apply();
        context.getSharedPreferences("study_panel", Context.MODE_PRIVATE).edit().clear().apply();
        StudyInboxJob.enable(context, false);
        BedtimePresenceReporter.clear();
        connection = null;
        conversation = null;
        scope = null;
        pending = null;
        draft = "";
        staged = List.of();
        studyFromSend = null;
        supportsAttachmentStorage = false;
        supportsStreaming = false;
        supportsVoiceTranscription = null;
        streamingText = "";
        streamingStatus = "";
        activeStreamConn.set(null);
        ChatReplyReceiver.cancelNotification(context);
        CompanionWidgetProvider.requestUpdate(context);
        maxTextChars = DEFAULT_TEXT_LIMIT;
        nextBefore = null;
        storage = null;
        supportsAttachments = false;
        openingAttachment = false;
        loadingOlder = false;
        cachedAt = 0L;
        lastSyncedAt = 0L;
        lastPluginNoticeAt = 0L;
        syncedEmotionLabel = "";
        recentNotices = List.of();
        rows.clear();
    }

    private String pendingStatus(String otherwise) {
        return canCheckPending() ? UNCONFIRMED : otherwise;
    }

    private static int codeOf(Exception error) {
        return error instanceof ChatConnection.Failure failure ? failure.code : 0;
    }

    private static boolean explicitlyRejected(Exception error) {
        return ChatReceipt.fromHttpError(codeOf(error)) == ChatReceipt.REJECTED || hasReason(error, "attachment_unavailable");
    }

    private static boolean hasReason(Exception error, String reason) {
        return error instanceof ChatConnection.Failure failure && reason.equals(failure.reason);
    }

    private void changed() { observers.forEach(Runnable::run); }

    private interface Work<T> { T run() throws Exception; }

    private <T> void perform(String working, Work<T> task, Consumer<T> success, Consumer<Exception> failure) {
        final int op = ++performSeq;
        busy = true;
        status = working;
        changed();
        worker.execute(() -> {
            try {
                T result = task.run();
                main.post(() -> {
                    if (op == performSeq) finish(() -> success.accept(result));
                });
            } catch (Exception error) {
                main.post(() -> {
                    if (op == performSeq) finish(() -> failure.accept(error));
                });
            }
        });
    }

    private void finish(Runnable update) {
        busy = false;
        sending = false;
        update.run();
        changed();
    }
}
