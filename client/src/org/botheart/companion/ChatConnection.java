package org.botheart.companion;

import android.content.Context;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyPermanentlyInvalidatedException;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.URI;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;
import javax.crypto.AEADBadTagException;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;

public record ChatConnection(String origin, String token, String identity) {
    private static final String KEY = "botheart-device-key";
    private static final String AES = "AES/GCM/NoPadding";
    private static final int MAX_STREAM_LINE_CHARS = 512 * 1024;
    private static final int MAX_STREAM_TOTAL_CHARS = 8 * 1024 * 1024;

    ChatConnection(String origin, String token) { this(origin, token, ""); }

    public ChatConnection {
        if (identity.length() > 128 || identity.contains("\n")) throw new IllegalArgumentException("Invalid chat identity");
    }

    @Override
    public String toString() {
        return "ChatConnection[origin=" + origin + ", token=<redacted>, identity=" + identity + "]";
    }

    String scope() {
        var uri = URI.create(origin);
        String service = uri.getHost().toLowerCase(Locale.ROOT) + ":" + (uri.getPort() < 0 ? 443 : uri.getPort());
        String binding = identity.isEmpty() ? "token:" + token : "chat:" + identity;
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest((service + "\n" + binding).getBytes(StandardCharsets.UTF_8));
            return java.util.Base64.getUrlEncoder().withoutPadding().encodeToString(digest);
        } catch (NoSuchAlgorithmException unavailable) {
            throw new AssertionError(unavailable);
        }
    }

    static String validateOrigin(String input) {
        URI uri = URI.create(input.strip());
        if (!"https".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null || uri.getRawUserInfo() != null
                || uri.getRawQuery() != null || uri.getRawFragment() != null
                || !(uri.getRawPath().isEmpty() || uri.getRawPath().equals("/"))) {
            throw new IllegalArgumentException("请输入完整的 HTTPS 服务地址，不含路径。");
        }
        return "https://" + uri.getRawAuthority();
    }

    JSONObject call(String method, String route, JSONObject body) throws Exception {
        return call(method, route, body, null);
    }

    JSONObject call(String method, String route, JSONObject body, String requestId) throws Exception {
        return call(method, route, body, requestId, null);
    }

    JSONObject messages(String requestId, String before) throws Exception {
        String route = before == null ? "messages" : "messages?before=" + URLEncoder.encode(before, StandardCharsets.UTF_8);
        return call("GET", route, null, requestId);
    }

    JSONObject mailAlerts(String cursor) throws Exception {
        return call("GET", "mail-alerts", null, null, cursor);
    }

    JSONObject callWhileAuthorized(String route, JSONObject body, BooleanSupplier authorized) throws Exception {
        return call("POST", route, body, null, null, authorized);
    }

    private JSONObject call(String method, String route, JSONObject body, String requestId, String mailCursor) throws Exception {
        return call(method, route, body, requestId, mailCursor, () -> true);
    }

    private JSONObject call(String method, String route, JSONObject body, String requestId, String mailCursor,
            BooleanSupplier authorized) throws Exception {
        if (!authorized.getAsBoolean()) throw new IOException("Request authorization changed");
        HttpsURLConnection connection;
        try { connection = (HttpsURLConnection) URI.create(origin + "/companion/v1/" + route).toURL().openConnection(); }
        catch (IOException failure) { throw new NotSent(failure); }
        connection.setInstanceFollowRedirects(false);
        connection.setConnectTimeout(10_000);
        boolean douyinRecovery = route.equals("douyin/recovery") || route.startsWith("douyin/recovery/");
        boolean anyrouterRecovery = route.equals("anyrouter/recovery") || route.startsWith("anyrouter/recovery/");
        boolean extRoute = route.equals("extensions/cards") || route.startsWith("extensions/");
        boolean phoneActionRoute = route.equals("device-capabilities") || route.startsWith("device-actions/")
                || route.equals("tts");
        connection.setReadTimeout(douyinRecovery || phoneActionRoute ? 15_000 : (anyrouterRecovery || extRoute) ? 30_000
                : method.equals("DELETE") && route.startsWith("attachments/") ? 10_000 : switch (route) {
            case "study" -> 10_000;
            case "attachments/storage" -> 10_000;
            case "mail-alerts" -> 30_000;
            case "usage-report-requests" -> 10_000;
            case "bedtime-presence" -> 10_000;
            default -> 180_000;
        });
        connection.setRequestMethod(method);
        if (!token.isEmpty()) connection.setRequestProperty("Authorization", "Bearer " + token);
        if (requestId != null) connection.setRequestProperty("X-BotHeart-Request-Id", requestId);
        if (mailCursor != null) connection.setRequestProperty("X-BotHeart-Mail-Cursor", mailCursor);
        try {
            if (body != null) {
                byte[] data = body.toString().getBytes(StandardCharsets.UTF_8);
                connection.setRequestProperty("Content-Type", "application/json");
                connection.setFixedLengthStreamingMode(data.length);
                connection.setDoOutput(true);
                OutputStream stream;
                try { stream = connection.getOutputStream(); }
                catch (IOException failure) { throw new NotSent(failure); }
                // A failure from write, close, or the response can leave delivery uncertain.
                try (var out = stream) {
                    if (!authorized.getAsBoolean()) throw new IOException("Request authorization changed");
                    out.write(data);
                }
            }
            int code = connection.getResponseCode();
            if (code == 204) return new JSONObject();
            if (code != 200 && !(code == 201 && route.equals("attachments"))) {
                throw new Failure(code, connection.getHeaderField("X-BotHeart-Error"));
            }
            try (var in = connection.getInputStream()) {
                int limit = (douyinRecovery || anyrouterRecovery) ? 128 * 1024
                        : extRoute ? 256 * 1024
                        : route.startsWith("attachments/") && !route.equals("attachments/storage")
                        ? 17_000_000 : route.equals("mail-alerts") ? 512 : 4_000_000;
                byte[] bytes = in.readNBytes(limit + 1);
                if (bytes.length > limit) throw new IOException("Response too large");
                return new JSONObject(new String(bytes, StandardCharsets.UTF_8));
            }
        } finally { connection.disconnect(); }
    }

    /** 流式下载二进制响应（用于 /tts/stream 直接接收 audio/mpeg，消除 Base64 膨胀与整句缓冲等待）。 */
    long downloadBinaryPost(String route, JSONObject body, java.io.File target, int maxBytes) throws Exception {
        var connection = (HttpsURLConnection) URI.create(origin + "/companion/v1/" + route).toURL().openConnection();
        connection.setInstanceFollowRedirects(false);
        connection.setConnectTimeout(10_000);
        connection.setReadTimeout(18_000);
        connection.setRequestMethod("POST");
        if (!token.isEmpty()) connection.setRequestProperty("Authorization", "Bearer " + token);
        connection.setRequestProperty("Accept", "audio/mpeg, application/octet-stream");
        try {
            if (body != null) {
                byte[] data = body.toString().getBytes(StandardCharsets.UTF_8);
                connection.setRequestProperty("Content-Type", "application/json");
                connection.setFixedLengthStreamingMode(data.length);
                connection.setDoOutput(true);
                try (var out = connection.getOutputStream()) {
                    out.write(data);
                }
            }
            int code = connection.getResponseCode();
            if (code != 200) {
                throw new Failure(code, connection.getHeaderField("X-BotHeart-Error"));
            }
            long total = 0L;
            byte[] buf = new byte[8192];
            try (var in = connection.getInputStream(); var out = new java.io.FileOutputStream(target)) {
                int n;
                while ((n = in.read(buf)) != -1) {
                    if (Thread.currentThread().isInterrupted()) {
                        throw new IOException("Download interrupted");
                    }
                    total += n;
                    if (total > maxBytes) {
                        throw new IOException("Binary response too large");
                    }
                    out.write(buf, 0, n);
                }
            }
            return total;
        } finally {
            connection.disconnect();
        }
    }

    JSONObject callStream(String route, JSONObject body, Consumer<JSONObject> onEvent,
            AtomicBoolean cancelled, Consumer<HttpsURLConnection> activeConnection) throws Exception {
        if (cancelled != null && cancelled.get()) throw new StreamCancelledBeforeSend();
        HttpsURLConnection connection;
        try { connection = (HttpsURLConnection) URI.create(origin + "/companion/v1/" + route).toURL().openConnection(); }
        catch (IOException failure) { throw new NotSent(failure); }
        connection.setInstanceFollowRedirects(false);
        connection.setConnectTimeout(10_000);
        connection.setReadTimeout(180_000);
        connection.setRequestMethod("POST");
        if (!token.isEmpty()) connection.setRequestProperty("Authorization", "Bearer " + token);
        connection.setRequestProperty("Accept", "application/x-ndjson");
        if (activeConnection != null) activeConnection.accept(connection);
        try {
            if (body != null) {
                byte[] data = body.toString().getBytes(StandardCharsets.UTF_8);
                connection.setRequestProperty("Content-Type", "application/json");
                connection.setFixedLengthStreamingMode(data.length);
                connection.setDoOutput(true);
                OutputStream stream;
                try { stream = connection.getOutputStream(); }
                catch (IOException failure) {
                    if (cancelled != null && cancelled.get()) throw new StreamCancelledBeforeSend();
                    throw new NotSent(failure);
                }
                try (var out = stream) {
                    if (cancelled != null && cancelled.get()) throw new StreamCancelledBeforeSend();
                    out.write(data);
                }
            }
            int code = connection.getResponseCode();
            if (code != 200) {
                throw new Failure(code, connection.getHeaderField("X-BotHeart-Error"));
            }
            JSONObject done = null;
            try (var reader = new BufferedReader(new InputStreamReader(connection.getInputStream(), StandardCharsets.UTF_8))) {
                String line;
                int totalChars = 0;
                while ((line = readBoundedLine(reader, MAX_STREAM_LINE_CHARS)) != null) {
                    if (cancelled != null && cancelled.get()) throw new StreamCancelled();
                    totalChars += line.length() + 1;
                    if (totalChars > MAX_STREAM_TOTAL_CHARS) throw new IOException("Stream response too large");
                    String trimmed = line.trim();
                    if (trimmed.isEmpty()) continue;
                    JSONObject event = new JSONObject(trimmed);
                    String type = event.optString("type", "");
                    if ("done".equals(type)) {
                        done = event;
                        break;
                    } else if ("error".equals(type)) {
                        throw new Failure(event.optInt("code", 500), event.optString("detail", ""));
                    } else if (onEvent != null) {
                        onEvent.accept(event);
                    }
                }
            } catch (IOException failure) {
                if (cancelled != null && cancelled.get()) throw new StreamCancelled();
                throw failure;
            }
            if (done == null) {
                if (cancelled != null && cancelled.get()) throw new StreamCancelled();
                throw new IOException("Stream ended before completion");
            }
            return done;
        } finally {
            if (activeConnection != null) activeConnection.accept(null);
            connection.disconnect();
        }
    }

    private static String readBoundedLine(BufferedReader reader, int maxChars) throws IOException {
        var sb = new StringBuilder();
        int ch;
        int rawChars = 0;
        boolean sawAny = false;
        while ((ch = reader.read()) != -1) {
            sawAny = true;
            if (ch == '\n') break;
            if (++rawChars > maxChars) throw new IOException("Stream line too long");
            if (ch == '\r') continue;
            sb.append((char) ch);
        }
        return sawAny ? sb.toString() : null;
    }

    static final class NotSent extends IOException {
        NotSent(IOException cause) { super(cause); }
    }

    static final class StreamCancelled extends IOException {
        StreamCancelled() { super("Stream cancelled by user"); }
    }

    static final class StreamCancelledBeforeSend extends IOException {
        StreamCancelledBeforeSend() { super("Stream cancelled before sending request body"); }
    }

    static final class Failure extends IOException {
        final int code;
        final String reason;
        Failure(int code, String reason) { this.code = code; this.reason = reason; }
    }

    private static SecretKey key(boolean create) throws Exception {
        var store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        var existing = (SecretKey) store.getKey(KEY, null);
        if (existing != null || !create) return existing;
        var generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        generator.init(new KeyGenParameterSpec.Builder(KEY, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
        return generator.generateKey();
    }

    static final Object PAIRING_NOTIFY_LOCK = new Object();

    static String activePairingGen(Context context) {
        synchronized (PAIRING_NOTIFY_LOCK) {
            var prefs = context.getSharedPreferences("chat_device", Context.MODE_PRIVATE);
            if (prefs.getString("token", "").isEmpty()) return "";
            return prefs.getString("pairing_gen", "");
        }
    }

    private static void clearConversationCaches(Context context) {
        try {
            Context app = context.getApplicationContext();
            var prefsDir = new java.io.File(app.getApplicationInfo().dataDir, "shared_prefs");
            var files = prefsDir.listFiles();
            if (files == null) return;
            for (var f : files) {
                String fname = f.getName();
                if (fname.startsWith("chat_conversation_") && fname.endsWith(".xml")) {
                    String prefName = fname.substring(0, fname.length() - 4);
                    app.getSharedPreferences(prefName, Context.MODE_PRIVATE).edit().clear().commit();
                    app.deleteSharedPreferences(prefName);
                }
            }
        } catch (Exception ignored) {
        }
    }

    static void clearPairingDisplayCaches(Context context) {
        synchronized (PAIRING_NOTIFY_LOCK) {
            Context app = context.getApplicationContext();
            app.getSharedPreferences("chat_state", Context.MODE_PRIVATE).edit()
                    .remove("widget_emotion")
                    .remove("widget_notice")
                    .remove("widget_scope")
                    .remove("widget_gen")
                    .commit();
            app.getSharedPreferences("calendar_cache", Context.MODE_PRIVATE).edit().clear().commit();
            QuickReplyJobService.clearQueuedAndCancelLocked(app);
            StudyStopSyncJob.clearPending(app);
            ChatReplyReceiver.cancelNotificationAndPendingLocked(app);
            CompanionWidgetProvider.requestUpdate(app);
        }
    }

    private static String nextPairingGen(Context context) {
        var meta = context.getApplicationContext().getSharedPreferences("chat_pairing_meta", Context.MODE_PRIVATE);
        long next = meta.getLong("seq", 0L) + 1L;
        meta.edit().putLong("seq", next).commit();
        return "p" + next;
    }

    static String ensureLegacyPairingGen(Context context) {
        synchronized (PAIRING_NOTIFY_LOCK) {
            Context app = context.getApplicationContext();
            var prefs = app.getSharedPreferences("chat_device", Context.MODE_PRIVATE);
            if (prefs.getString("token", "").isEmpty()) return "";
            String existing = prefs.getString("pairing_gen", "");
            if (!existing.isEmpty()) return existing;
            // 存量已配对设备首次升级时安全补发一次 pairing_gen 并清理不可信旧展示缓存（R4-04）
            String migrated = nextPairingGen(app);
            prefs.edit().putString("pairing_gen", migrated).commit();
            app.getSharedPreferences("chat_state", Context.MODE_PRIVATE).edit()
                    .remove("widget_emotion")
                    .remove("widget_notice")
                    .remove("widget_scope")
                    .remove("widget_gen")
                    .commit();
            CompanionWidgetProvider.requestUpdate(app);
            return migrated;
        }
    }

    void save(Context context) throws Exception {
        synchronized (PAIRING_NOTIFY_LOCK) {
            clearPairingDisplayCaches(context);
            var cipher = Cipher.getInstance(AES);
            cipher.init(Cipher.ENCRYPT_MODE, key(true));
            cipher.updateAAD(origin.getBytes(StandardCharsets.UTF_8));
            byte[] credential = (identity + "\n" + token).getBytes(StandardCharsets.UTF_8);
            String gen = nextPairingGen(context);
            var prefs = context.getSharedPreferences("chat_device", Context.MODE_PRIVATE);
            if (!prefs.edit().putString("origin", origin).putString("iv", Base64.encodeToString(cipher.getIV(), Base64.NO_WRAP))
                    .putString("token", Base64.encodeToString(cipher.doFinal(credential), Base64.NO_WRAP))
                    .putString("pairing_gen", gen).commit()) {
                throw new IOException("Unable to save device credential");
            }
            UsageReportRequests.pairingSaved(context, this);
            BedtimePresenceReporter.clear(context);
            CompanionWidgetProvider.requestUpdate(context);
        }
    }

    static ChatConnection load(Context context) throws Exception {
        synchronized (PAIRING_NOTIFY_LOCK) {
            var prefs = context.getSharedPreferences("chat_device", Context.MODE_PRIVATE);
            String encrypted = prefs.getString("token", "");
            if (encrypted.isEmpty()) return null;
            try {
                String origin = validateOrigin(prefs.getString("origin", ""));
                var secret = key(false);
                if (secret == null) throw new Corrupt(null);
                var iv = Base64.decode(prefs.getString("iv", ""), Base64.NO_WRAP);
                var ciphertext = Base64.decode(encrypted, Base64.NO_WRAP);
                if (iv.length == 0 || ciphertext.length < 16) throw new Corrupt(null);
                var cipher = Cipher.getInstance(AES);
                cipher.init(Cipher.DECRYPT_MODE, secret, new GCMParameterSpec(128, iv));
                cipher.updateAAD(origin.getBytes(StandardCharsets.UTF_8));
                String credential = new String(cipher.doFinal(ciphertext), StandardCharsets.UTF_8);
                ensureLegacyPairingGen(context);
                int separator = credential.indexOf('\n');
                return separator < 0 ? new ChatConnection(origin, credential)
                        : new ChatConnection(origin, credential.substring(separator + 1), credential.substring(0, separator));
            } catch (Exception failure) {
                if (isPermanent(failure)) throw new Corrupt(failure);
                throw failure;
            }
        }
    }

    static boolean isPermanent(Throwable failure) {
        return failure instanceof AEADBadTagException || failure instanceof KeyPermanentlyInvalidatedException
                || failure instanceof IllegalArgumentException;
    }

    static final class Corrupt extends IOException {
        Corrupt(Throwable cause) { super("Stored device credential is invalid", cause); }
    }

    static void clear(Context context) {
        synchronized (PAIRING_NOTIFY_LOCK) {
            MailAlertJob.disable(context);
            UsageReportRequests.clear(context);
            BedtimePresenceReporter.clear(context);
            context.getSharedPreferences("chat_device", Context.MODE_PRIVATE).edit().clear().commit();
            clearConversationCaches(context);
            clearPairingDisplayCaches(context);
            try {
                var store = KeyStore.getInstance("AndroidKeyStore");
                store.load(null);
                if (store.containsAlias(KEY)) store.deleteEntry(KEY);
            } catch (Exception ignored) {
            }
        }
    }
}
