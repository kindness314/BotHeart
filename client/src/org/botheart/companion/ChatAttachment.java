package org.botheart.companion;

import android.content.Context;
import android.net.Uri;
import android.provider.OpenableColumns;
import android.util.Base64;
import android.webkit.MimeTypeMap;
import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

public record ChatAttachment(String id, String name, String mime, String localName, String thumbnail) {
    ChatAttachment(String id, String name, String mime, String localName) {
        this(id, name, mime, localName, "");
    }
    static final int MAX_BYTES = 12 * 1024 * 1024;
    static final int MAX_COUNT = 4;
    private static final long VIEWER_CACHE_TTL_MS = 24L * 3600_000L;
    private static final long VIEWER_CACHE_MAX_BYTES = 32L * 1024 * 1024;

    private static void deleteTreeQuietly(File node) {
        if (node == null || !node.exists()) return;
        File[] children = node.listFiles();
        if (children != null) {
            for (File child : children) deleteTreeQuietly(child);
        }
        node.delete();
    }

    static void pruneViewerCache(Context context) {
        // 顺带回收因上次解绑异步清理中途被系统强杀而残留的 *-trash-* 目录
        File[] cacheItems = context.getCacheDir().listFiles();
        if (cacheItems != null) {
            for (File item : cacheItems) {
                if (item.getName().startsWith("chat-viewers-trash-")) deleteTreeQuietly(item);
            }
        }
        File[] fileItems = context.getFilesDir().listFiles();
        if (fileItems != null) {
            for (File item : fileItems) {
                if (item.getName().startsWith("chat-drafts-trash-")) deleteTreeQuietly(item);
            }
        }
        var dir = new File(context.getCacheDir(), "chat-viewers");
        File[] files = dir.listFiles();
        if (files == null || files.length == 0) return;
        long cutoff = System.currentTimeMillis() - VIEWER_CACHE_TTL_MS;
        var kept = new ArrayList<File>(files.length);
        long total = 0L;
        for (File file : files) {
            if (!file.isFile()) continue;
            if (file.lastModified() < cutoff) {
                file.delete();
            } else {
                kept.add(file);
                total += file.length();
            }
        }
        if (total > VIEWER_CACHE_MAX_BYTES) {
            kept.sort(Comparator.comparingLong(File::lastModified));
            for (File file : kept) {
                if (total <= VIEWER_CACHE_MAX_BYTES) break;
                long len = file.length();
                if (file.delete()) total -= len;
            }
        }
    }
    static final class Invalid extends IOException {
        Invalid(String message) { super(message); }
    }

    static List<ChatAttachment> read(JSONArray array, boolean local) {
        if (array == null) return List.of();
        var attachments = new ArrayList<ChatAttachment>(array.length());
        for (int index = 0; index < array.length(); index++) {
            var value = array.optJSONObject(index);
            if (value == null) continue;
            String id = value.optString("id");
            String localName = local ? value.optString("local") : "";
            if (!localName.matches("part-[A-Za-z0-9._-]+")) localName = "";
            if (id.matches("[0-9a-f]{32}") || (id.isEmpty() && !localName.isEmpty())) {
                attachments.add(new ChatAttachment(id, value.optString("name", "附件"),
                        value.optString("mime", "application/octet-stream"), localName, value.optString("thumbnail")));
            }
        }
        return List.copyOf(attachments);
    }

    static JSONArray serialize(List<ChatAttachment> attachments) throws JSONException {
        var array = new JSONArray();
        for (var attachment : attachments) {
            array.put(new JSONObject().put("id", attachment.id).put("name", attachment.name)
                    .put("mime", attachment.mime).put("local", attachment.localName));
        }
        return array;
    }

    static List<ChatAttachment> readStored(String json) throws JSONException {
        return read(new JSONArray(json), true);
    }

    static File draftDirectory(Context context, String scope) {
        return new File(new File(context.getFilesDir(), "chat-drafts"), scope);
    }

    static File newDraftFile(Context context, String scope, String mime) throws IOException {
        return temporaryFile(draftDirectory(context, scope), mime);
    }

    private static File temporaryFile(File directory, String mime) throws IOException {
        if (!directory.isDirectory() && !directory.mkdirs()) throw new IOException("Cannot create attachment directory");
        String extension = mime.equals("audio/mp4") ? "m4a" : MimeTypeMap.getSingleton().getExtensionFromMimeType(mime);
        return File.createTempFile("part-", extension == null ? ".bin" : "." + extension, directory);
    }

    static ChatAttachment pick(Context context, String scope, Uri uri) throws IOException {
        var resolver = context.getContentResolver();
        String name = "附件";
        try (var cursor = resolver.query(uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (cursor != null && cursor.moveToFirst() && !cursor.isNull(0)) name = cursor.getString(0);
        }
        String mime = resolver.getType(uri);
        if (mime == null || mime.equals("application/octet-stream")) {
            int dot = name.lastIndexOf('.');
            if (dot >= 0) mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(name.substring(dot + 1).toLowerCase(Locale.ROOT));
        }
        if (mime == null) mime = "application/octet-stream";
        if (mime.startsWith("video/")) throw new Invalid("暂不支持视频附件。");
        var file = newDraftFile(context, scope, mime);
        try (var in = resolver.openInputStream(uri); var out = Files.newOutputStream(file.toPath())) {
            if (in == null) throw new Invalid("无法读取此附件。");
            byte[] buffer = new byte[8192];
            long total = 0;
            for (int count; (count = in.read(buffer)) != -1; ) {
                total += count;
                if (total > MAX_BYTES) throw new Invalid("单个附件不能超过 12 MiB。");
                out.write(buffer, 0, count);
            }
            if (total == 0) throw new Invalid("无法发送空附件。");
        } catch (IOException | RuntimeException failure) {
            file.delete();
            throw failure;
        }
        return new ChatAttachment("", name.isBlank() ? "附件" : name, mime, file.getName());
    }

    File localFile(Context context, String scope) {
        return localName.isEmpty() ? null : new File(draftDirectory(context, scope), localName);
    }

    void deleteLocal(Context context, String scope) {
        var file = localFile(context, scope);
        if (file != null) file.delete();
    }

    ChatAttachment upload(Context context, String scope, ChatConnection connection) throws Exception {
        var file = localFile(context, scope);
        if (file == null || !file.isFile() || file.length() <= 0 || file.length() > MAX_BYTES) {
            throw new IOException("附件不可用或超过大小限制");
        }
        var body = new JSONObject().put("name", name).put("mime", mime)
                .put("data", Base64.encodeToString(Files.readAllBytes(file.toPath()), Base64.NO_WRAP));
        var uploaded = connection.call("POST", "attachments", body);
        String remoteId = uploaded.getString("id");
        if (!remoteId.matches("[0-9a-f]{32}")) throw new IOException("Invalid attachment ID");
        return new ChatAttachment(remoteId, uploaded.optString("name", name), uploaded.optString("mime", mime), localName);
    }

    ChatAttachment remoteOnly() { return new ChatAttachment(id, name, mime, "", thumbnail); }
    ChatAttachment localOnly() { return new ChatAttachment("", name, mime, localName); }

    File viewerFile(Context context, String scope, ChatConnection connection) throws Exception {
        var local = localFile(context, scope);
        if (local != null && local.isFile()) return local;
        if (id.isEmpty()) throw new IOException("Attachment unavailable");
        var downloaded = connection.call("GET", "attachments/" + id, null);
        if (!id.equals(downloaded.optString("id"))) throw new IOException("Invalid attachment ID");
        byte[] bytes = Base64.decode(downloaded.getString("data"), Base64.DEFAULT);
        if (bytes.length == 0 || bytes.length > MAX_BYTES) throw new IOException("Invalid attachment size");
        pruneViewerCache(context);
        var file = temporaryFile(new File(context.getCacheDir(), "chat-viewers"), mime);
        try {
            Files.write(file.toPath(), bytes);
            return file;
        } catch (IOException failure) {
            file.delete();
            throw failure;
        }
    }
}
