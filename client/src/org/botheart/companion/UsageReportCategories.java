package org.botheart.companion;

import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.BiFunction;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

final class UsageReportCategories {
    static final String CHAT = "即时通讯";
    static final String COMMUNITY = "社区与内容";
    static final String SHORT_VIDEO = "短视频";
    static final String LONG_VIDEO = "长视频";
    static final String VIDEO = "视频（未细分）";
    static final String STUDY = "学习与课程";
    static final String WORK = "办公协作";
    static final String AI = "AI 助手";
    static final String BROWSER = "浏览器与搜索";
    static final String TOOL = "系统与工具";
    static final String READING = "阅读与资讯";
    static final String MUSIC = "音乐与音频";
    static final String SHOPPING = "购物与外卖";
    static final String TRAVEL = "出行与地图";
    static final String FINANCE = "支付与理财";
    static final String HEALTH = "运动与健康";
    static final String PHOTO = "摄影与剪辑";
    static final String GAME = "游戏";
    static final String OTHER = "其他";
    static final List<String> OPTIONS = List.of(CHAT, COMMUNITY, SHORT_VIDEO, LONG_VIDEO, MUSIC, GAME,
            STUDY, WORK, AI, BROWSER, READING, TOOL, SHOPPING, TRAVEL, FINANCE, HEALTH, PHOTO, VIDEO, OTHER);

    private static final Set<String> SYSTEM_SERVICES = Set.of(
            "android", "com.android.systemui", "com.android.launcher", "com.android.launcher2",
            "com.android.launcher3", "com.google.android.apps.nexuslauncher", "com.miui.home",
            "com.android.permissioncontroller", "com.google.android.permissioncontroller",
            "com.android.packageinstaller", "com.google.android.packageinstaller", "com.miui.packageinstaller",
            "com.android.providers.downloads", "com.android.providers.media", "com.google.android.providers.media.module",
            "com.android.providers.settings", "com.google.android.gms", "com.google.android.gsf");

    private static final Map<String, String> KNOWN = Map.ofEntries(
            Map.entry("com.tencent.mm", CHAT), Map.entry("com.tencent.mobileqq", CHAT),
            Map.entry("com.tencent.qqlite", CHAT), Map.entry("org.telegram.messenger", CHAT), Map.entry("com.whatsapp", CHAT),
            Map.entry("com.xingin.xhs", COMMUNITY),
            Map.entry("com.zhihu.android", COMMUNITY), Map.entry("com.sina.weibo", COMMUNITY),
            Map.entry("com.baidu.tieba", COMMUNITY), Map.entry("com.discord", COMMUNITY),
            Map.entry("com.ss.android.ugc.aweme", SHORT_VIDEO), Map.entry("com.ss.android.ugc.aweme.lite", SHORT_VIDEO),
            Map.entry("com.zhiliaoapp.musically", SHORT_VIDEO), Map.entry("com.smile.gifmaker", SHORT_VIDEO),
            Map.entry("com.kuaishou.nebula", SHORT_VIDEO),
            Map.entry("com.qiyi.video", LONG_VIDEO), Map.entry("com.tencent.qqlive", LONG_VIDEO),
            Map.entry("com.youku.phone", LONG_VIDEO), Map.entry("com.hunantv.imgo.activity", LONG_VIDEO),
            Map.entry("com.netflix.mediaclient", LONG_VIDEO),
            Map.entry("com.chaoxing.mobile", STUDY), Map.entry("com.duolingo", STUDY),
            Map.entry("cn.com.open.mooc", STUDY), Map.entry("com.xuetangx.mobile", STUDY),
            Map.entry("com.netease.edu.study", STUDY),
            Map.entry("com.alibaba.android.rimet", WORK), Map.entry("com.tencent.wework", WORK),
            Map.entry("com.ss.android.lark", WORK), Map.entry("com.tencent.wemeet.app", WORK),
            Map.entry("cn.wps.moffice_eng", WORK), Map.entry("com.microsoft.teams", WORK), Map.entry("com.microsoft.office.outlook", WORK),
            Map.entry("com.openai.chatgpt", AI), Map.entry("com.anthropic.claude", AI),
            Map.entry("com.deepseek.chat", AI), Map.entry("com.larus.nova", AI), Map.entry("com.google.android.apps.bard", AI),
            Map.entry("com.miui.voiceassist", AI),
            Map.entry("com.android.chrome", BROWSER), Map.entry("org.mozilla.firefox", BROWSER),
            Map.entry("com.microsoft.emmx", BROWSER), Map.entry("com.quark.browser", BROWSER),
            Map.entry("com.UCMobile", BROWSER), Map.entry("com.baidu.searchbox", BROWSER),
            Map.entry("com.tencent.weread", READING), Map.entry("com.ss.android.article.news", READING),
            Map.entry("com.dragon.read", READING), Map.entry("com.ireadercity", READING),
            Map.entry("com.netease.cloudmusic", MUSIC), Map.entry("com.tencent.qqmusic", MUSIC),
            Map.entry("com.kugou.android", MUSIC), Map.entry("com.ximalaya.ting.android", MUSIC),
            Map.entry("com.spotify.music", MUSIC),
            Map.entry("com.taobao.taobao", SHOPPING), Map.entry("com.jingdong.app.mall", SHOPPING),
            Map.entry("com.xunmeng.pinduoduo", SHOPPING), Map.entry("com.sankuai.meituan", SHOPPING),
            Map.entry("me.ele", SHOPPING), Map.entry("com.sankuai.meituan.takeoutnew", SHOPPING),
            Map.entry("com.autonavi.minimap", TRAVEL), Map.entry("com.baidu.BaiduMap", TRAVEL),
            Map.entry("com.sdu.didi.psnger", TRAVEL), Map.entry("com.MobileTicket", TRAVEL),
            Map.entry("com.eg.android.AlipayGphone", FINANCE), Map.entry("com.unionpay", FINANCE),
            Map.entry("com.chinamworld.main", FINANCE), Map.entry("com.icbc", FINANCE),
            Map.entry("com.gotokeep.keep", HEALTH), Map.entry("com.mi.health", HEALTH),
            Map.entry("com.huawei.health", HEALTH), Map.entry("com.xiaomi.hm.health", HEALTH),
            Map.entry("com.lemon.lv", PHOTO), Map.entry("com.campmobile.snow", PHOTO),
            Map.entry("com.meitu.meiyancamera", PHOTO), Map.entry("com.google.android.apps.photos", PHOTO));

    private static final Map<String, UsageReport.AppInfo> CATALOG = Map.ofEntries(
            Map.entry("com.tencent.mtt", new UsageReport.AppInfo("QQ 浏览器", BROWSER)),
            Map.entry("mark.via", new UsageReport.AppInfo("Via 浏览器", BROWSER)),
            Map.entry("com.cat.readall", new UsageReport.AppInfo("悟空浏览器", BROWSER)),
            Map.entry("com.tencent.tim", new UsageReport.AppInfo("TIM", WORK)),
            Map.entry("com.shanbay.sentence", new UsageReport.AppInfo("扇贝单词", STUDY)),
            Map.entry("com.xiaomi.smarthome", new UsageReport.AppInfo("米家", TOOL)),
            Map.entry("com.mipay.wallet", new UsageReport.AppInfo("小米钱包", FINANCE)),
            Map.entry("com.android.settings", new UsageReport.AppInfo("设置", TOOL)),
            Map.entry("com.tencent.hunyuan.app.chat", new UsageReport.AppInfo("腾讯元宝", AI)),
            Map.entry("com.aliyun.tongyi", new UsageReport.AppInfo("千问", AI)),
            Map.entry("com.moonshot.kimichat", new UsageReport.AppInfo("Kimi", AI)),
            Map.entry("com.zhipuai.qingyan", new UsageReport.AppInfo("智谱清言", AI)),
            Map.entry("com.netease.edu.ucmooc", new UsageReport.AppInfo("中国大学 MOOC", STUDY)),
            Map.entry("tv.danmaku.bili", new UsageReport.AppInfo("哔哩哔哩", VIDEO)));

    private UsageReportCategories() {}

    static String automatic(String packageName, String platformCategory) {
        var catalog = CATALOG.get(packageName);
        if (catalog != null) return catalog.category();
        String known = KNOWN.get(packageName);
        if (known != null) return known;
        return switch (platformCategory) {
            case "视频" -> VIDEO;
            case "社交" -> COMMUNITY;
            case "资讯" -> READING;
            case "地图与导航" -> TRAVEL;
            case "摄影与图片" -> PHOTO;
            case "无障碍" -> TOOL;
            default -> platformCategory;
        };
    }

    static UsageReport.AppInfo resolve(String name, UsageReport.AppInfo saved, UsageReport.AppInfo installed,
            Map<String, String> overrides) {
        String label = installed.label();
        if (label == null || label.isBlank() || name.equals(label)) label = saved.label();
        if (label == null || label.isBlank() || name.equals(label)) {
            var catalog = CATALOG.get(name);
            if (catalog != null) label = catalog.label();
        }
        return UsageReport.appInfo(name, label, automatic(name, installed.category()), overrides);
    }

    static boolean isSystemService(String packageName) {
        return SYSTEM_SERVICES.contains(packageName);
    }

    static JSONObject forDisplay(JSONObject stored, Map<String, String> overrides,
            BiFunction<String, UsageReport.AppInfo, UsageReport.AppInfo> lookup) throws JSONException {
        JSONArray apps = stored.optJSONArray("apps");
        if (apps == null || apps.length() == 0) return stored;
        var result = shallowCopy(stored);
        var reclassified = new JSONArray();
        var totals = new HashMap<String, Long>();
        for (int i = 0; i < apps.length(); i++) {
            var source = apps.getJSONObject(i);
            long millis = source.optLong("millis", source.optInt("minutes") * 60_000L);
            if (millis <= 0) continue;
            String packageName = source.getString("package");
            if (isSystemService(packageName)) {
                result.put("legacy_system_time", true);
                continue;
            }
            var app = shallowCopy(source);
            var saved = new UsageReport.AppInfo(source.optString("label"), source.optString("category", OTHER));
            var metadata = resolve(packageName, saved, lookup.apply(packageName, saved), overrides);
            app.put("label", metadata.label()).put("category", metadata.category());
            reclassified.put(app);
            totals.merge(metadata.category(), millis, Long::sum);
        }
        return result.put("apps", reclassified).put("categories", rows(totals));
    }

    private static JSONObject shallowCopy(JSONObject source) throws JSONException {
        var copy = new JSONObject();
        var keys = source.keys();
        while (keys.hasNext()) {
            String key = keys.next();
            copy.put(key, source.get(key));
        }
        return copy;
    }

    static JSONArray rows(Map<String, Long> totals) throws JSONException {
        var rows = new JSONArray();
        for (var entry : totals.entrySet().stream().sorted(Map.Entry.<String, Long>comparingByValue(Comparator.reverseOrder())
                .thenComparing(Map.Entry::getKey)).toList()) {
            long millis = entry.getValue();
            rows.put(new JSONObject().put("label", entry.getKey()).put("minutes", UsageReport.minutes(millis)).put("millis", millis));
        }
        return rows;
    }
}
