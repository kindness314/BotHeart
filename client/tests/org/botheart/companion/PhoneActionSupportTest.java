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
}
