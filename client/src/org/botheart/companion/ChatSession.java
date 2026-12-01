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
import java.util.function.Consumer;
import java.util.stream.Collectors;
import org.json.JSONArray;
import org.json.JSONObject;

/** Keeps a single chat operation alive while Android recreates the UI. */
final class ChatSession {
    private static final String DEFAULT_ORIGIN = "";
    private static final String PAIRED = "已配对 · BotHeart 私聊";
    private static final String UNCONFIRMED = "未收到发送回执。请在「更多」中刷新对话。";
    private static final String CREDENTIAL_UNREADABLE = "暂时无法读取设备凭据，请重试。原授权可能仍有效，可在 QQ 撤销。";
    private static ChatSession instance;

    record Line(boolean mine, String text, List<ChatAttachment> attachments) {}
    record Pending(String id, String origin, String draft, long sentAt, List<ChatAttachment> attachments) {
        String text() { return draft.strip(); }
    }
    private record Restored(Pending pending, List<ChatAttachment> staged, String recoveredDraft, boolean readyToCheck,
                            String origin, ChatConnection connection, boolean corrupt, boolean unreadable) {}
    private record Posted(JSONObject response, List<ChatAttachment> attachments) {}
    private static final class UploadFailed extends IOException {
        UploadFailed(Exception cause) { super(cause); }
    }
    private static final class TrackingNotSaved extends IOException {}

    private final Context context;
    private final SharedPreferences local;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final java.util.concurrent.ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Set<Runnable> observers = new HashSet<>();
    private boolean started;

    ChatConnection connection;
    StudyTask studyFromSend;
    String pairOrigin;
    String draft;
    String pairCode = "";
    String status = "";
    boolean busy, sending;
    boolean restoring = true, credentialUnreadable;
    Pending pending;
    List<Line> rows = new ArrayList<>();
    List<ChatAttachment> staged = List.of();
    boolean supportsAttachments;

    // Accessed on the main thread by the chat Activity.
    static ChatSession get(Context context, String savedDraft) {
        if (instance == null) instance = new ChatSession(context.getApplicationContext(), savedDraft);
        return instance;
    }

    private ChatSession(Context context, String savedDraft) {
        this.context = context;
        local = context.getSharedPreferences("chat_state", Context.MODE_PRIVATE);
        draft = savedDraft;
        pairOrigin = DEFAULT_ORIGIN;
    }

    void attach(Runnable observer) {
        observers.add(observer);
        observer.run();
        if (!started) {
            started = true;
            restoreCredential(true);
        }
    }

    void detach(Runnable observer) { observers.remove(observer); }

    void retryCredential() {
        if (!busy && credentialUnreadable) restoreCredential(false);
    }

    private void restoreCredential(boolean initial) {
        restoring = true;
        perform("正在读取设备凭据…", () -> {
            Pending saved = null;
            List<ChatAttachment> savedStaged = List.of();
            String recoveredDraft = "";
            boolean readyToCheck = true;
            if (initial) {
                String requestId = local.getString("request_id", null);
                if (requestId != null) saved = new Pending(requestId, local.getString("request_origin", ""),
                        local.getString("request_draft", ""), local.getLong("request_sent_at", 0),
                        ChatAttachment.readStored(local.getString("request_attachments", "[]")));
                savedStaged = ChatAttachment.readStored(local.getString("staged_attachments", "[]"));
                recoveredDraft = local.getString("recovered_draft", "");
                readyToCheck = local.getBoolean("request_post_started", true);
                var kept = new HashSet<String>();
                for (var item : savedStaged) kept.add(item.localName());
                if (saved != null) for (var item : saved.attachments()) kept.add(item.localName());
                var files = ChatAttachment.draftDirectory(context).listFiles();
                if (files != null) for (var file : files) if (!kept.contains(file.getName())) file.delete();
            }
            ChatConnection loaded = null;
            boolean corrupt = false, unreadable = false;
            try {
                loaded = ChatConnection.load(context);
            } catch (ChatConnection.Corrupt invalid) {
                ChatConnection.clear(context);
                corrupt = true;
            } catch (Exception unavailable) {
                unreadable = true;
            }
            var origin = local.getString("pair_origin", loaded == null ? DEFAULT_ORIGIN : loaded.origin());
            return new Restored(saved, savedStaged, recoveredDraft, readyToCheck, origin, loaded, corrupt, unreadable);
        }, result -> {
            restoring = false;
            credentialUnreadable = result.unreadable();
            pairOrigin = result.origin();
            if (initial) {
                pending = result.pending();
                staged = result.staged();
                if (draft.isBlank()) draft = result.recoveredDraft();
                // An Activity bundle may have been saved before this request was submitted.
                if (pending != null && draft.equals(pending.draft())) draft = "";
                if (pending != null && !result.readyToCheck()) {
                    restorePendingDraft(pending, "附件发送已中断，消息已放回输入框。");
                }
            }
            connection = result.connection();
            if (connection != null) refresh();
            else if (result.unreadable()) status = CREDENTIAL_UNREADABLE;
            else if (result.corrupt()) status = "设备凭据无法读取，请重新配对。";
            else status = pending == null ? "" : "上一条消息仍待确认。请重新配对后核对。";
        }, failure -> {
            restoring = false;
            credentialUnreadable = true;
            status = CREDENTIAL_UNREADABLE;
        });
    }

    boolean saveOrigin(String origin) {
        if (restoring) return false;
        if (!local.edit().putString("pair_origin", origin).commit()) return false;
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
            var paired = new ChatConnection(endpoint.origin(), response.getString("token"));
            try { paired.save(context); }
            catch (Exception failure) {
                try { paired.call("DELETE", "device", null); } catch (Exception ignored) { }
                throw failure;
            }
            return paired;
        }, paired -> {
            connection = paired;
            credentialUnreadable = false;
            pairCode = "";
            refresh();
        }, error -> status = switch (codeOf(error)) {
            case 401 -> "配对码无效、已过期或已使用，请在 QQ 重新申请。";
            case 429 -> "配对尝试过多，请稍后再试。";
            default -> "无法完成配对。请检查网络和服务地址后重试。";
        });
    }

    boolean canCheckPending() {
        return pending != null && connection != null && connection.origin().equals(pending.origin());
    }

    void refresh() {
        if (busy || connection == null) return;
        var current = connection;
        var checking = canCheckPending() ? pending : null;
        perform("正在读取对话…", () -> current.call("GET", "messages", null, checking == null ? null : checking.id()),
                response -> {
                    var history = response.optJSONArray("messages");
                    if (history == null) {
                        status = pendingStatus("无法读取对话，保留当前内容。");
                        return;
                    }
                    var latest = new ArrayList<Line>(history.length());
                    for (int index = 0; index < history.length(); index++) {
                        var row = history.optJSONObject(index);
                        if (row != null) latest.add(new Line("user".equals(row.optString("role")), row.optString("content"),
                                ChatAttachment.read(row.optJSONArray("attachments"), false)));
                    }
                    rows = latest;
                    supportsAttachments = response.optBoolean("supports_attachments");
                    if (checking == null) {
                        status = pendingStatus(PAIRED);
                    } else if (resolve(checking, response, false) == ChatReceipt.UNCONFIRMED) {
                        status = response.has("receipt") ? "服务端暂未确认上一条消息。请稍后刷新对话。"
                                : "服务未返回该消息的回执，发送结果仍待确认。";
                    }
                }, error -> {
                    if (codeOf(error) == 401) authorizationLost();
                    else status = pendingStatus("无法刷新对话，保留当前内容。");
                });
    }

    void updateDraft(String value) {
        draft = value;
        if (local.contains("recovered_draft")) local.edit().putString("recovered_draft", value).apply();
    }

    boolean canStageAttachment() {
        return !busy && pending == null && connection != null && supportsAttachments && staged.size() < ChatAttachment.MAX_COUNT;
    }

    void pickAttachment(Uri uri) {
        if (!canStageAttachment()) return;
        perform("正在读取附件…", () -> ChatAttachment.pick(context, uri), this::stageAttachment,
                error -> status = error instanceof ChatAttachment.Invalid invalid ? invalid.getMessage() : "无法读取此附件。");
    }

    void stageAttachment(ChatAttachment attachment) {
        if (!canStageAttachment()) {
            attachment.deleteLocal(context);
            return;
        }
        var updated = new ArrayList<>(staged);
        updated.add(attachment);
        if (saveStaged(updated)) status = PAIRED;
        else attachment.deleteLocal(context);
        changed();
    }

    void removeAttachment(ChatAttachment attachment) {
        if (busy || pending != null) return;
        var updated = new ArrayList<>(staged);
        if (!updated.remove(attachment)) return;
        if (saveStaged(updated)) attachment.deleteLocal(context);
        changed();
    }

    private boolean saveStaged(List<ChatAttachment> attachments) {
        try {
            if (local.edit().putString("staged_attachments", ChatAttachment.serialize(attachments).toString())
                    .putString("recovered_draft", draft).commit()) {
                staged = List.copyOf(attachments);
                return true;
            }
        } catch (org.json.JSONException invalid) { }
        status = "无法保存附件，请重试。";
        return false;
    }

    void openAttachment(ChatAttachment attachment, Consumer<File> open) {
        if (busy || connection == null) return;
        var current = connection;
        perform("正在打开附件…", () -> attachment.viewerFile(context, current), file -> {
            status = pendingStatus(PAIRED);
            open.accept(file);
        }, error -> {
            if (codeOf(error) == 401) authorizationLost();
            else status = error instanceof ChatConnection.Failure failure && failure.code == 404
                    ? "此附件已无法下载。" : "无法打开附件，请重试。";
        });
    }

    void send() {
        if (busy || pending != null || connection == null || (draft.isBlank() && staged.isEmpty())
                || (!staged.isEmpty() && !supportsAttachments)) return;
        if (draft.strip().startsWith("/")) {
            status = "请输入私聊正文。App 不执行 QQ 斜杠命令。";
            changed();
            return;
        }
        var current = connection;
        var sent = new Pending(UUID.randomUUID().toString(), current.origin(), draft, System.currentTimeMillis(), staged);
        pending = sent;
        draft = "";
        staged = List.of();
        sending = true;
        perform("正在等待 BotHeart 回复…", () -> {
            savePending(sent, sent.attachments().isEmpty());
            var uploaded = new ArrayList<ChatAttachment>(sent.attachments().size());
            var body = new JSONObject().put("text", sent.text()).put("request_id", sent.id());
            if (!sent.attachments().isEmpty()) {
                var ids = new JSONArray();
                try {
                    for (var attachment : sent.attachments()) {
                        var item = attachment.upload(context, current);
                        uploaded.add(item);
                        ids.put(item.id());
                    }
                } catch (Exception failure) {
                    throw new UploadFailed(failure);
                }
                body.put("attachments", ids);
                savePending(new Pending(sent.id(), sent.origin(), sent.draft(), System.currentTimeMillis(), uploaded), true);
            }
            return new Posted(current.call("POST", "chat", body), uploaded);
        }, posted -> {
            var response = posted.response();
            pending = atPostTime(sent);
            var outcome = resolve(pending, response, true);
            if (outcome == ChatReceipt.UNCONFIRMED) status = UNCONFIRMED;
            else if (pending == null && (outcome == ChatReceipt.ACCEPTED || outcome == ChatReceipt.COMPLETED)) {
                studyFromSend = StudyTask.parse(response.optJSONObject("study"));
                var attachments = ChatAttachment.read(response.optJSONArray("attachments"), false);
                if (attachments.isEmpty()) attachments = posted.attachments().stream().map(ChatAttachment::remoteOnly).toList();
                rows.add(new Line(true, sent.text(), attachments));
                if (response.opt("reply") instanceof String reply && !reply.isBlank()) rows.add(new Line(false, reply, List.of()));
            }
        }, error -> {
            int code = codeOf(error);
            pending = atPostTime(sent);
            if (error instanceof TrackingNotSaved) {
                restorePendingDraft(sent, "无法保存发送记录，消息尚未发送。请重试。");
            } else if (error instanceof UploadFailed upload) {
                int uploadCode = codeOf((Exception) upload.getCause());
                restorePendingDraft(sent, uploadCode == 413 || uploadCode == 415 || uploadCode == 422
                        ? "服务无法接收此附件。请移除该附件或换一个文件。" : "附件上传失败，消息已放回输入框。请重试。");
                if (uploadCode == 401) authorizationLost();
            } else if (code == 401) authorizationLost();
            else if (error instanceof ChatConnection.NotSent) {
                restorePendingDraft(sent, "无法连接服务，消息未发送，已放回输入框。");
            } else if (ChatReceipt.fromHttpError(code) == ChatReceipt.REJECTED) {
                restorePendingDraft(sent, "服务拒绝了这条消息。请检查正文和附件后再发送。");
            } else {
                status = UNCONFIRMED;
            }
        });
    }

    private Pending atPostTime(Pending sent) {
        return new Pending(sent.id(), sent.origin(), sent.draft(), local.getLong("request_sent_at", sent.sentAt()), sent.attachments());
    }

    private void savePending(Pending sent, boolean postStarted) throws Exception {
        // Save the draft and request ID before any transmission. Record entry into POST separately from uploads.
        if (!local.edit().putString("request_id", sent.id()).putString("request_origin", sent.origin())
                .putString("request_draft", sent.draft()).putLong("request_sent_at", sent.sentAt())
                .putString("request_attachments", ChatAttachment.serialize(sent.attachments()).toString())
                .putBoolean("request_post_started", postStarted).remove("staged_attachments").remove("recovered_draft").commit()) {
            throw new TrackingNotSaved();
        }
    }

    private ChatReceipt resolve(Pending sent, JSONObject response, boolean posted) {
        var receipt = response.optJSONObject("receipt");
        String id = receipt != null ? receipt.optString("request_id") : response.has("receipt") ? "" : null;
        var outcome = ChatReceipt.resolve(sent.id(), id, receipt == null ? "" : receipt.optString("status"),
                posted && response.opt("reply") instanceof String);
        switch (outcome) {
            case ACCEPTED, COMPLETED -> {
                if (clearPending()) {
                    for (var attachment : sent.attachments()) attachment.deleteLocal(context);
                    status = outcome == ChatReceipt.COMPLETED ? "消息已送达" : "服务端已收到上一条消息，可刷新查看回复。";
                }
            }
            case REJECTED -> restorePendingDraft(sent, "服务暂未接收这条消息。请稍后再发送。");
            case ABSENT -> {
                if (ChatReceipt.absentIsFinal(sent.sentAt(), System.currentTimeMillis())) {
                    restorePendingDraft(sent, "服务端没有收到这条消息，已放回输入框。");
                } else {
                    status = "服务端尚未见到这条消息，请稍后再核对。";
                }
            }
            case UNCONFIRMED -> { }
        }
        return outcome;
    }

    private void restorePendingDraft(Pending sent, String message) {
        var restored = sent.attachments().stream().map(ChatAttachment::localOnly).collect(Collectors.toList());
        try {
            String recovered = draft.isBlank() ? sent.draft() : draft;
            var update = clearPendingFields().putString("staged_attachments", ChatAttachment.serialize(restored).toString())
                    .putString("recovered_draft", recovered);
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
        return local.edit().remove("request_id").remove("request_origin").remove("request_draft")
                .remove("request_sent_at").remove("request_attachments").remove("request_post_started");
    }

    void dismissPending() {
        if (busy || pending == null) return;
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
        status = pending == null ? "设备授权已失效，请重新配对。" : "设备授权已失效。请重新配对后核对上一条消息。";
    }

    private void unpair() {
        ChatConnection.clear(context);
        connection = null;
        supportsAttachments = false;
        rows.clear();
    }

    private String pendingStatus(String otherwise) {
        if (pending == null) return otherwise;
        return canCheckPending() ? UNCONFIRMED : "上一条消息属于原服务，当前服务无法核对。";
    }

    private static int codeOf(Exception error) {
        return error instanceof ChatConnection.Failure failure ? failure.code : 0;
    }

    private void changed() { observers.forEach(Runnable::run); }

    private interface Work<T> { T run() throws Exception; }

    private <T> void perform(String working, Work<T> task, Consumer<T> success, Consumer<Exception> failure) {
        busy = true;
        status = working;
        changed();
        worker.execute(() -> {
            try {
                T result = task.run();
                main.post(() -> finish(() -> success.accept(result)));
            } catch (Exception error) {
                main.post(() -> finish(() -> failure.accept(error)));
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
