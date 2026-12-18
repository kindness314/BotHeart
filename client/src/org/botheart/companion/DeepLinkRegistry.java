package org.botheart.companion;

import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import java.io.InputStream;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Phone Agent Phase 3：本机只读安全 DeepLink 白名单注册表。
 * 严格约束：
 * 1. 只接受内置 assets/deeplinks.json 中的白名单 entry_id（绝不信任外部任意 URI，绝不收录支付/付款码/转账入口）；
 * 2. 启动前强制校验目标包已安装、Intent 限定 package 且 resolveActivity 非空。
 */
public final class DeepLinkRegistry {
    public record Entry(String id, String appName, String pkg, String uriTemplate) {}

    private static volatile Map<String, Entry> cachedEntries;

    private DeepLinkRegistry() {}

    static Map<String, Entry> parseEntries(String rawJson) {
        if (rawJson == null || rawJson.isBlank()) return Collections.emptyMap();
        var map = new LinkedHashMap<String, Entry>();
        try {
            JSONArray arr = new JSONArray(rawJson);
            for (int i = 0; i < arr.length(); i++) {
                JSONObject o = arr.optJSONObject(i);
                if (o == null) continue;
                String id = o.optString("id", "").trim().toLowerCase(Locale.ROOT);
                String appName = o.optString("app_name", "").trim();
                String pkg = o.optString("package", "").trim();
                String tpl = o.optString("uri_template", "").trim();
                if (!id.isEmpty() && !pkg.isEmpty() && !tpl.isEmpty()) {
                    map.put(id, new Entry(id, appName.isEmpty() ? pkg : appName, pkg, tpl));
                }
            }
        } catch (Exception ignored) {
        }
        return Collections.unmodifiableMap(map);
    }

    static String buildUri(Entry entry, String query) {
        if (entry == null) return "";
        String clean = query == null ? "" : query.replaceAll("[\\x00-\\x1f\\x7f]", "").trim();
        if (clean.length() > 80) clean = clean.substring(0, 80);
        String encoded = URLEncoder.encode(clean, StandardCharsets.UTF_8).replace("+", "%20");
        return entry.uriTemplate().replace("{query}", encoded);
    }

    private static Map<String, Entry> loadEntries(Context context) {
        Map<String, Entry> existing = cachedEntries;
        if (existing != null) return existing;
        try (InputStream is = context.getApplicationContext().getAssets().open("deeplinks.json")) {
            byte[] bytes = is.readAllBytes();
            Map<String, Entry> parsed = parseEntries(new String(bytes, StandardCharsets.UTF_8));
            cachedEntries = parsed;
            return parsed;
        } catch (Exception ignored) {
            return Collections.emptyMap();
        }
    }

    public static PhoneActionExecutor.Result open(Context context, JSONObject params) {
        if (context == null || params == null) {
            return PhoneActionExecutor.Result.fail("直达参数为空。");
        }
        String entryId = params.optString("entry_id", "").trim().toLowerCase(Locale.ROOT);
        String query = params.optString("query", "").trim();
        Map<String, Entry> entries = loadEntries(context);
        Entry entry = entries.get(entryId);
        if (entry == null) {
            return PhoneActionExecutor.Result.fail("不支持或不在安全白名单内的应用直达入口：" + entryId);
        }
        if (entry.uriTemplate().contains("{query}") && query.isEmpty()) {
            return PhoneActionExecutor.Result.fail("直达「" + entry.appName() + "」需要提供搜索关键词。");
        }
        PackageManager pm = context.getPackageManager();
        if (pm.getLaunchIntentForPackage(entry.pkg()) == null) {
            return PhoneActionExecutor.Result.fail("手机未安装「" + entry.appName() + "」，无法直达。");
        }
        String uriStr = buildUri(entry, query);
        Intent intent = new Intent(Intent.ACTION_VIEW, Uri.parse(uriStr))
                .setPackage(entry.pkg())
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        if (intent.resolveActivity(pm) == null) {
            // 当前版本 App 不支持该 DeepLink 入口时，安全回退打开主入口让多步流程继续
            Intent launch = pm.getLaunchIntentForPackage(entry.pkg());
            if (launch == null) {
                return PhoneActionExecutor.Result.fail("「" + entry.appName() + "」当前版本不支持该直达入口。");
            }
            launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            context.startActivity(launch);
            return PhoneActionExecutor.Result.ok("已打开「" + entry.appName() + "」（当前版本暂不支持直达搜索页，已打开主页）。");
        }
        context.startActivity(intent);
        var details = new JSONObject();
        try {
            details.put("entry_id", entry.id()).put("package", entry.pkg());
        } catch (Exception ignored) {}
        return new PhoneActionExecutor.Result(true, "已直达「" + entry.appName() + "」：" + query, details);
    }
}
