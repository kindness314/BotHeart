package org.botheart.companion;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.util.List;
import org.junit.Test;

public class VoiceV2PipelineTest {

    @Test
    public void wakeWordSecondaryVerificationAcceptsWakeAndRejectsTvNoise() {
        assertTrue(AsrTextNormalizer.matchesWakeWord("小心小心"));
        assertTrue(AsrTextNormalizer.matchesWakeWord("小新小新"));
        assertTrue(AsrTextNormalizer.matchesWakeWord("晓心"));
        assertTrue(AsrTextNormalizer.matchesWakeWord(""));
        assertTrue(AsrTextNormalizer.matchesWakeWord("心"));
        assertFalse(AsrTextNormalizer.matchesWakeWord("今天的天气预报显示北京晴转多云"));
        assertFalse(AsrTextNormalizer.matchesWakeWord("欢迎收看新闻联播"));
    }

    @Test
    public void trailingHesitationDetectionWorks() {
        assertTrue(AsrTextNormalizer.hasTrailingHesitation("帮我查一下那个"));
        assertTrue(AsrTextNormalizer.hasTrailingHesitation("今天中午嗯"));
        assertFalse(AsrTextNormalizer.hasTrailingHesitation("打开手电筒"));
    }

    @Test
    public void dynamicEntityCorrectionOnlyFixesUniqueNearMatches() {
        List<String> apps = List.of("高德地图", "网易云音乐", "学习通");
        List<String> contacts = List.of("张小明", "李华");
        assertEquals("打开学习通", AsrTextNormalizer.correctDynamicEntities("打开学习铜", apps, contacts));
        assertEquals("给张小明打电话", AsrTextNormalizer.correctDynamicEntities("给张小名打电话", apps, contacts));
        // 歧义候选不误改
        List<String> ambiguous = List.of("张大明", "张二明");
        assertEquals("给张小明打电话", AsrTextNormalizer.correctDynamicEntities("给张小明打电话", apps, ambiguous));
    }

    @Test
    public void fastCommandRouterParsesVolumeTimersAlarmsAndSkipsChat() {
        LocalFastCommandRouter.Match vol = LocalFastCommandRouter.tryMatch("把媒体音量调到30%");
        assertNotNull(vol);
        assertEquals("control", vol.actionPayload().optString("action"));
        assertEquals(30, vol.actionPayload().optJSONObject("params").optInt("value"));

        LocalFastCommandRouter.Match volHalf = LocalFastCommandRouter.tryMatch("音量设为一半");
        assertNotNull(volHalf);
        assertEquals(50, volHalf.actionPayload().optJSONObject("params").optInt("value"));

        LocalFastCommandRouter.Match timer = LocalFastCommandRouter.tryMatch("十分钟后提醒我喝水");
        assertNotNull(timer);
        assertEquals("set_timer", timer.actionPayload().optString("action"));
        assertEquals(600, timer.actionPayload().optJSONObject("params").optInt("seconds"));
        assertEquals("喝水", timer.actionPayload().optJSONObject("params").optString("message"));

        LocalFastCommandRouter.Match halfHour = LocalFastCommandRouter.tryMatch("半小时倒计时");
        assertNotNull(halfHour);
        assertEquals(1800, halfHour.actionPayload().optJSONObject("params").optInt("seconds"));

        LocalFastCommandRouter.Match alarm = LocalFastCommandRouter.tryMatch("定一个七点半的闹钟起床");
        assertNotNull(alarm);
        assertEquals("set_alarm", alarm.actionPayload().optString("action"));
        assertEquals(7, alarm.actionPayload().optJSONObject("params").optInt("hour"));
        assertEquals(30, alarm.actionPayload().optJSONObject("params").optInt("minute"));
        assertEquals("起床", alarm.actionPayload().optJSONObject("params").optString("message"));

        LocalFastCommandRouter.Match pmAlarm = LocalFastCommandRouter.tryMatch("下午三点十五分闹钟开会");
        assertNotNull(pmAlarm);
        assertEquals(15, pmAlarm.actionPayload().optJSONObject("params").optInt("hour"));
        assertEquals(15, pmAlarm.actionPayload().optJSONObject("params").optInt("minute"));

        // 绝不截胡正常对话或疑问句
        assertNull(LocalFastCommandRouter.tryMatch("为什么十分钟后还没下雨吗"));
        assertNull(LocalFastCommandRouter.tryMatch("今天晚上想吃点什么好呢"));
    }

    @Test
    public void chineseNumberParsingCoversCommonSpeechForms() {
        assertEquals(10, LocalFastCommandRouter.parseCnOrArabicInt("十"));
        assertEquals(15, LocalFastCommandRouter.parseCnOrArabicInt("十五"));
        assertEquals(30, LocalFastCommandRouter.parseCnOrArabicInt("三十"));
        assertEquals(45, LocalFastCommandRouter.parseCnOrArabicInt("四十五"));
        assertEquals(100, LocalFastCommandRouter.parseCnOrArabicInt("一百"));
        assertEquals(2, LocalFastCommandRouter.parseCnOrArabicInt("两"));
        assertEquals(75, LocalFastCommandRouter.parseCnOrArabicInt("75"));
    }
}
