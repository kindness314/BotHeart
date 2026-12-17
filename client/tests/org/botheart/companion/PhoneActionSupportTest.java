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
        assertTrue(HeartNotificationListener.isSensitiveNotification("Security", "One-Time verification code 8899"));
        assertFalse(HeartNotificationListener.isSensitiveNotification("微信", "张三：晚上一起吃饭吗？"));

        assertTrue(HeartAccessibilityService.isHighRiskLabel("确认支付 ¥99.00"));
        assertTrue(HeartAccessibilityService.isHighRiskLabel("删除全部聊天记录"));
        assertTrue(HeartAccessibilityService.isHighRiskLabel("发送"));
        assertFalse(HeartAccessibilityService.isHighRiskLabel("打开设置"));
        assertFalse(HeartAccessibilityService.isHighRiskLabel("返回"));
    }
}
