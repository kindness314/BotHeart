package org.botheart.companion;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.util.Calendar;
import org.junit.Test;

public class PhoneActionSupportTest {
    @Test
    public void matchesAssistantComponentStrings() {
        assertTrue(AssistantStatusHelper.matchesPackage(
                "org.botheart.companion/.HeartAssistantService", "org.botheart.companion"));
        assertTrue(AssistantStatusHelper.matchesPackage(
                "org.botheart.companion/org.botheart.companion.HeartAssistantService", "org.botheart.companion"));
        assertFalse(AssistantStatusHelper.matchesPackage(
                "com.miui.voiceassist/com.xiaomi.voiceassistant.AssistInteractionService", "org.botheart.companion"));
        assertFalse(AssistantStatusHelper.matchesPackage("", "org.botheart.companion"));
    }

    @Test
    public void detectsExplicitScreenReadingIntents() {
        assertTrue(ScreenContextExtractor.shouldAutoAttachScreen("帮我看一眼屏幕上写的啥"));
        assertTrue(ScreenContextExtractor.shouldAutoAttachScreen("翻译一下当前页面"));
        assertTrue(ScreenContextExtractor.shouldAutoAttachScreen("总结这页内容"));
        assertFalse(ScreenContextExtractor.shouldAutoAttachScreen("明天早上八点叫我起床"));
        assertFalse(ScreenContextExtractor.shouldAutoAttachScreen("打开高德地图"));
    }

    @Test
    public void convertsIsoDaysAndFormatsDurations() {
        assertEquals(Calendar.MONDAY, PhoneActionExecutor.isoToCalendarDay(1));
        assertEquals(Calendar.SUNDAY, PhoneActionExecutor.isoToCalendarDay(7));
        assertEquals(-1, PhoneActionExecutor.isoToCalendarDay(0));
        assertEquals(-1, PhoneActionExecutor.isoToCalendarDay(8));

        assertEquals("30秒", PhoneActionExecutor.formatDuration(30));
        assertEquals("5分钟", PhoneActionExecutor.formatDuration(300));
        assertEquals("1小时2分钟5秒", PhoneActionExecutor.formatDuration(3725));
    }

    @Test
    public void normalizesAppLookupNames() {
        assertEquals("b站", InstalledAppIndex.normalize("  B 站 "));
        assertEquals("wechat", InstalledAppIndex.normalize("We-Chat"));
    }

    @Test
    public void filtersSensitiveNotificationsAndHighRiskUiLabels() {
        assertTrue(HeartNotificationListener.isSensitiveNotification("工商银行", "您的登录验证码为 123456"));
        assertTrue(HeartNotificationListener.isSensitiveNotification("支付宝", "您刚刚转账扣款 500 元"));
        assertTrue(HeartNotificationListener.isSensitiveNotification("Security", "One-Time verification code 8899"));
        assertFalse(HeartNotificationListener.isSensitiveNotification("微信", "张三：晚上一起吃饭吗？"));

        assertTrue(HeartAccessibilityService.isHighRiskLabel("确认支付 ¥99.00"));
        assertTrue(HeartAccessibilityService.isHighRiskLabel("删除全部聊天记录"));
        assertTrue(HeartAccessibilityService.isHighRiskLabel("发送"));
        assertTrue(HeartAccessibilityService.isHighRiskLabel("授权登录"));
        assertFalse(HeartAccessibilityService.isHighRiskLabel("打开设置"));
        assertFalse(HeartAccessibilityService.isHighRiskLabel("返回"));

        // Sensitive packages & narrowed screen keywords
        assertTrue(ScreenContextExtractor.isSensitivePackage("com.eg.android.AlipayGphone"));
        assertFalse(ScreenContextExtractor.shouldAutoAttachScreen("总结一下我今天的计划"));
        assertFalse(ScreenContextExtractor.shouldAutoAttachScreen("这是什么意思"));
    }

    @Test
    public void normalizesAsrHomophonesAndStripsLeadingWakeWord() {
        assertEquals("打开手电筒", AsrTextNormalizer.normalize("小心小心打开手电同"));
        assertEquals("打开高德地图", AsrTextNormalizer.normalize("小心小心，打开高得地图"));
        assertEquals("查看燕大课表", AsrTextNormalizer.normalize("查看烟大课表"));
        assertEquals("打开哔哩哔哩", AsrTextNormalizer.normalize("打开必理必理"));
        assertEquals("打开明日方舟", AsrTextNormalizer.normalize("打开明日放舟"));
        assertEquals("下一首", AsrTextNormalizer.normalize("下一手"));
        // Normal chess discussion MUST NOT be corrupted
        assertEquals("你觉得围棋下一手走哪里好", AsrTextNormalizer.normalize("你觉得围棋下一手走哪里好"));
    }

    @Test
    public void routesLocalInstantFastCommandsSafely() {
        assertEquals("control", LocalFastCommandRouter.tryMatch("帮我打开手电筒").actionPayload().optString("action"));
        assertEquals("media_control", LocalFastCommandRouter.tryMatch("下一首").actionPayload().optString("action"));
        assertEquals("media_control", LocalFastCommandRouter.tryMatch("下一首歌").actionPayload().optString("action"));
        assertEquals("device_status", LocalFastCommandRouter.tryMatch("还有多少电？").actionPayload().optString("action"));
        // Normal conversation and complex commands MUST NOT be intercepted
        assertEquals(null, LocalFastCommandRouter.tryMatch("你今天心情怎么样"));
        assertEquals(null, LocalFastCommandRouter.tryMatch("明天早上八点叫我起床"));
        assertEquals(null, LocalFastCommandRouter.tryMatch("帮我打开微信给妈妈发消息"));

        // Lock-screen privacy boundary (including calendar_add, run_scene & control DND/settings)
        assertTrue(PhoneActionExecutor.requiresUnlockedDevice("read_notifications"));
        assertTrue(PhoneActionExecutor.requiresUnlockedDevice("open_app"));
        assertTrue(PhoneActionExecutor.requiresUnlockedDevice("calendar_add"));
        assertTrue(PhoneActionExecutor.requiresUnlockedDevice("run_scene"));
        assertFalse(PhoneActionExecutor.requiresUnlockedDevice("set_alarm"));
        assertFalse(PhoneActionExecutor.requiresUnlockedDevice("media_control"));
        assertFalse(PhoneActionExecutor.requiresUnlockedDevice("device_status"));
    }
}
