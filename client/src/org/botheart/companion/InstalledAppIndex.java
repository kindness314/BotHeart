package org.botheart.companion;

import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.util.Log;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicLong;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * 本机可启动应用索引与常用中英文简称映射。
 * 仅扫描 MAIN/LAUNCHER 应用，供 phone_open_app 模糊匹配与上报伴侣能力。
 */
public final class InstalledAppIndex {
    public record AppEntry(String packageName, String label) {}

    private static final int MAX_APPS = 300;
    private static final long SYNC_INTERVAL_MS = 10 * 60 * 1000L;
    private static final ExecutorService SYNC_EXECUTOR = Executors.newSingleThreadExecutor();
    private static final AtomicLong LAST_SYNC_MS = new AtomicLong(0L);

    private static final Map<String, String[]> ALIASES = buildAliases();

    private InstalledAppIndex() {}

    private static Map<String, String[]> buildAliases() {
        var map = new HashMap<String, String[]>();
        map.put("微信", new String[]{"com.tencent.mm"});
        map.put("wechat", new String[]{"com.tencent.mm"});
        map.put("qq", new String[]{"com.tencent.mobileqq"});
        map.put("支付宝", new String[]{"com.eg.android.AlipayGphone"});
        map.put("alipay", new String[]{"com.eg.android.AlipayGphone"});
        map.put("高德", new String[]{"com.autonavi.minimap"});
        map.put("高德地图", new String[]{"com.autonavi.minimap"});
        map.put("amap", new String[]{"com.autonavi.minimap"});
        map.put("百度地图", new String[]{"com.baidu.BaiduMap"});
        map.put("b站", new String[]{"tv.danmaku.bili"});
        map.put("哔哩哔哩", new String[]{"tv.danmaku.bili"});
        map.put("bilibili", new String[]{"tv.danmaku.bili"});
        map.put("抖音", new String[]{"com.ss.android.ugc.aweme"});
        map.put("网易云", new String[]{"com.netease.cloudmusic"});
        map.put("网易云音乐", new String[]{"com.netease.cloudmusic"});
        map.put("qq音乐", new String[]{"com.tencent.qqmusic"});
        map.put("酷狗", new String[]{"com.kugou.android"});
        map.put("学习通", new String[]{"com.chaoxing.mobile"});
        map.put("超星", new String[]{"com.chaoxing.mobile"});
        map.put("小红书", new String[]{"com.xingin.xhs"});
        map.put("淘宝", new String[]{"com.taobao.taobao"});
        map.put("京东", new String[]{"com.jingdong.app.mall"});
        map.put("美团", new String[]{"com.sankuai.meituan"});
        map.put("拼多多", new String[]{"com.xunmeng.pinduoduo"});
        map.put("知乎", new String[]{"com.zhihu.android"});
        map.put("微博", new String[]{"com.sina.weibo"});
        map.put("设置", new String[]{"com.android.settings"});
        map.put("settings", new String[]{"com.android.settings"});
        map.put("相机", new String[]{"com.android.camera"});
        map.put("相册", new String[]{"com.miui.gallery", "com.google.android.apps.photos"});
        map.put("图库", new String[]{"com.miui.gallery"});
        map.put("时钟", new String[]{"com.android.deskclock"});
        map.put("闹钟", new String[]{"com.android.deskclock"});
        map.put("clock", new String[]{"com.android.deskclock"});
        map.put("alarm", new String[]{"com.android.deskclock"});
        map.put("日历", new String[]{"com.android.calendar", "com.xiaomi.calendar"});
        map.put("calendar", new String[]{"com.android.calendar", "com.xiaomi.calendar"});
        map.put("计算器", new String[]{"com.miui.calculator", "com.android.calculator2"});
        map.put("calculator", new String[]{"com.miui.calculator", "com.android.calculator2"});
        map.put("camera", new String[]{"com.android.camera"});
        map.put("gallery", new String[]{"com.miui.gallery", "com.google.android.apps.photos"});
        map.put("notes", new String[]{"com.miui.notes"});
        map.put("笔记", new String[]{"com.miui.notes"});
        map.put("备忘录", new String[]{"com.miui.notes"});
        map.put("浏览器", new String[]{"com.android.browser", "com.microsoft.emmx", "com.android.chrome"});
        map.put("chrome", new String[]{"com.android.chrome"});
        map.put("edge", new String[]{"com.microsoft.emmx"});
        map.put("明日方舟", new String[]{"com.hypergryph.arknights", "com.hypergryph.arknights.bilibili"});
        map.put("方舟", new String[]{"com.hypergryph.arknights", "com.hypergryph.arknights.bilibili"});
        return map;
    }

    public static List<AppEntry> listLaunchableApps(Context context) {
        var result = new LinkedHashMap<String, AppEntry>();
        try {
            PackageManager pm = context.getPackageManager();
            var intent = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
            List<ResolveInfo> infos = pm.queryIntentActivities(intent, 0);
            for (ResolveInfo ri : infos) {
                if (ri == null || ri.activityInfo == null) continue;
                String pkg = ri.activityInfo.packageName;
                if (pkg == null || pkg.isEmpty() || result.containsKey(pkg)) continue;
                CharSequence rawLabel = ri.loadLabel(pm);
                String label = rawLabel == null ? pkg : rawLabel.toString().trim();
                if (label.isEmpty()) label = pkg;
                if (label.length() > 60) label = label.substring(0, 60);
                result.put(pkg, new AppEntry(pkg, label));
            }
        } catch (Exception ignored) {
        }
        var list = new ArrayList<>(result.values());
        list.sort(Comparator.comparing(a -> a.label().toLowerCase(Locale.ROOT)));
        if (list.size() > MAX_APPS) {
            return list.subList(0, MAX_APPS);
        }
        return list;
    }

    public static AppEntry resolveApp(Context context, String appName, String explicitPackage) {
        PackageManager pm = context.getPackageManager();
        String needle = appName == null ? "" : normalize(appName);

        // 1. 先查本机可信中英文别名表（防止服务端模糊包名覆盖微信/高德等高频官方应用）
        if (!needle.isEmpty()) {
            String[] aliased = ALIASES.get(needle);
            if (aliased != null) {
                for (String candidatePkg : aliased) {
                    if (pm.getLaunchIntentForPackage(candidatePkg) != null) {
                        String label = appName.trim();
                        try {
                            CharSequence cs = pm.getApplicationLabel(pm.getApplicationInfo(candidatePkg, 0));
                            if (cs != null && cs.length() > 0) label = cs.toString().trim();
                        } catch (Exception ignored) {}
                        return new AppEntry(candidatePkg, label);
                    }
                }
            }
        }

        // 2. 次选显式传入包名
        if (explicitPackage != null && !explicitPackage.isBlank()) {
            String pkg = explicitPackage.trim();
            if (pm.getLaunchIntentForPackage(pkg) != null) {
                String label = appName != null && !appName.isBlank() ? appName.trim() : pkg;
                try {
                    CharSequence cs = pm.getApplicationLabel(pm.getApplicationInfo(pkg, 0));
                    if (cs != null && cs.length() > 0) label = cs.toString().trim();
                } catch (Exception ignored) {}
                return new AppEntry(pkg, label);
            }
        }
        if (needle.isEmpty()) return null;

        // 2. 扫描已安装应用：精确匹配 -> 前缀匹配 -> 包含匹配
        List<AppEntry> apps = listLaunchableApps(context);
        AppEntry prefixMatch = null;
        AppEntry containsMatch = null;
        for (AppEntry app : apps) {
            String normLabel = normalize(app.label());
            String normPkg = app.packageName().toLowerCase(Locale.ROOT);
            if (normLabel.equals(needle) || normPkg.equals(needle)) {
                return app;
            }
            if (prefixMatch == null && (normLabel.startsWith(needle) || needle.startsWith(normLabel))) {
                prefixMatch = app;
            }
            if (containsMatch == null && (normLabel.contains(needle) || normPkg.contains(needle))) {
                containsMatch = app;
            }
        }
        return prefixMatch != null ? prefixMatch : containsMatch;
    }

    static String normalize(String s) {
        if (s == null) return "";
        return s.trim().toLowerCase(Locale.ROOT).replaceAll("[\\s·\\-_]+", "");
    }

    public static JSONObject toCapabilitiesJson(Context context, boolean assistantActive) throws Exception {
        var apps = listLaunchableApps(context);
        var arr = new JSONArray();
        for (AppEntry app : apps) {
            arr.put(new JSONObject().put("package", app.packageName()).put("label", app.label()));
        }
        return new JSONObject()
                .put("supports_phone_actions", true)
                .put("assistant_active", assistantActive)
                .put("ui_protocol", 2)
                .put("voice_metrics", VoiceMetrics.toJson(context))
                .put("installed_apps", arr);
    }

    public static void syncCapabilitiesAsync(Context context, ChatConnection connection, boolean force) {
        if (context == null || connection == null) return;
        long now = System.currentTimeMillis();
        long prev = LAST_SYNC_MS.get();
        if (!force && now - prev < SYNC_INTERVAL_MS) return;
        if (!LAST_SYNC_MS.compareAndSet(prev, now)) return;
        Context appCtx = context.getApplicationContext();
        SYNC_EXECUTOR.execute(() -> {
            try {
                boolean active = AssistantStatusHelper.isDefaultAssistant(appCtx);
                JSONObject payload = toCapabilitiesJson(appCtx, active);
                JSONObject resp = connection.call("POST", "device-capabilities", payload);
                Log.i("BotHeart", "syncCapabilities ok: " + resp);
            } catch (Throwable err) {
                Log.w("BotHeart", "syncCapabilities failed: " + err.getClass().getSimpleName() + ": " + err.getMessage(), err);
                LAST_SYNC_MS.compareAndSet(now, 0L);
            }
        });
    }
}
