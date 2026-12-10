package org.botheart.companion;

import static org.junit.Assert.assertEquals;

import java.util.Map;
import org.json.JSONObject;
import org.junit.Test;

public class UsageReportCategoriesTest {
    @Test public void automaticCategoriesDistinguishChatVideoLearningAndAi() {
        assertEquals("即时通讯", UsageReportCategories.automatic("com.tencent.mm", "社交"));
        assertEquals("短视频", UsageReportCategories.automatic("com.ss.android.ugc.aweme", "视频"));
        assertEquals("长视频", UsageReportCategories.automatic("com.qiyi.video", "视频"));
        assertEquals("视频（未细分）", UsageReportCategories.automatic("tv.danmaku.bili", "社交"));
        assertEquals("学习与课程", UsageReportCategories.automatic("com.chaoxing.mobile", "其他"));
        assertEquals("学习与课程", UsageReportCategories.automatic("com.netease.edu.ucmooc", "其他"));
        assertEquals("AI 助手", UsageReportCategories.automatic("com.openai.chatgpt", "效率工具"));
        for (String name : new String[] {"com.moonshot.kimichat", "com.zhipuai.qingyan",
                "com.tencent.hunyuan.app.chat", "com.aliyun.tongyi", "com.miui.voiceassist"}) {
            assertEquals(name, "AI 助手", UsageReportCategories.automatic(name, "其他"));
        }
        assertEquals("游戏", UsageReportCategories.automatic("org.example.unknown", "游戏"));
    }

    @Test public void cachedReportReclassifiesPreciselyWithoutChangingTheStoredRows() throws Exception {
        var stored = new JSONObject("""
                {"total_millis":199999,"apps":[
                  {"package":"com.ss.android.ugc.aweme","category":"视频","millis":90000,"minutes":1},
                  {"package":"com.qiyi.video","category":"视频","millis":70000,"minutes":1},
                  {"package":"com.tencent.mm","category":"社交","millis":39999,"minutes":0}]}
                """);
        var view = UsageReportCategories.forDisplay(stored, Map.of("com.tencent.mm", "办公协作"), (name, fallback) -> fallback);
        var categories = view.getJSONArray("categories");
        assertEquals("短视频", categories.getJSONObject(0).getString("label"));
        assertEquals(90_000L, categories.getJSONObject(0).getLong("millis"));
        assertEquals("长视频", categories.getJSONObject(1).getString("label"));
        assertEquals("办公协作", categories.getJSONObject(2).getString("label"));
        assertEquals(199_999L, view.getLong("total_millis"));
        assertEquals("社交", stored.getJSONArray("apps").getJSONObject(2).getString("category"));
    }

    @Test public void archiveHidesUnusedAppsAndServicesButKeepsSubminuteUsage() throws Exception {
        var stored = new JSONObject("""
                {"total_millis":100000,"apps":[
                  {"package":"com.android.systemui","category":"系统与工具","millis":80000},
                  {"package":"unused","category":"游戏","minutes":0},
                  {"package":"com.tencent.mm","category":"即时通讯","millis":20000,"minutes":0}]}
                """);
        var view = UsageReportCategories.forDisplay(stored, Map.of(), (name, category) -> category);
        var apps = view.getJSONArray("apps");
        assertEquals(1, apps.length());
        assertEquals("com.tencent.mm", apps.getJSONObject(0).getString("package"));
        var categories = view.getJSONArray("categories");
        assertEquals(1, categories.length());
        assertEquals(20_000L, categories.getJSONObject(0).getLong("millis"));
        assertEquals(100_000L, view.getLong("total_millis"));
        assertEquals(true, view.getBoolean("legacy_system_time"));
    }

    @Test public void archivedPackageNamesRecoverWithoutLosingSavedMetadata() throws Exception {
        var stored = new JSONObject("""
                {"apps":[
                  {"package":"org.example.reader","label":"org.example.reader","category":"阅读与资讯","minutes":3},
                  {"package":"com.tencent.mtt","label":"com.tencent.mtt","category":"其他","minutes":2},
                  {"package":"org.example.unknown","label":"My App","category":"其他","minutes":1}]}
                """);
        var view = UsageReportCategories.forDisplay(stored, Map.of("org.example.reader", "学习与课程"),
                (name, saved) -> name.equals("org.example.reader")
                        ? new UsageReport.AppInfo("本地阅读器", "其他") : saved);
        var apps = view.getJSONArray("apps");
        assertEquals("本地阅读器", apps.getJSONObject(0).getString("label"));
        assertEquals("学习与课程", apps.getJSONObject(0).getString("category"));
        assertEquals("QQ 浏览器", apps.getJSONObject(1).getString("label"));
        assertEquals("浏览器与搜索", apps.getJSONObject(1).getString("category"));
        assertEquals("My App", apps.getJSONObject(2).getString("label"));
        assertEquals("其他", apps.getJSONObject(2).getString("category"));
        assertEquals("org.example.reader", stored.getJSONArray("apps").getJSONObject(0).getString("label"));
    }
}
