package org.botheart.companion;

import org.json.JSONObject;

/**
 * 本机毫秒级直通快路径路由（断网/弱网/电梯内同样可用）。
 * 严格约束：仅匹配完全无歧义的纯硬件/媒体/电量短指令，绝不截胡正常聊天或复杂语义请求。
 */
public final class LocalFastCommandRouter {
    public record Match(JSONObject actionPayload, String summary) {}

    private LocalFastCommandRouter() {}

    public static Match tryMatch(String rawText) {
        if (rawText == null) return null;
        String clean = rawText.trim()
                .replaceAll("[，,。.！!？?\\s]+", "")
                .replaceAll("^(请|帮我|给我|帮忙|麻烦|把)", "");
        if (clean.isEmpty() || clean.length() > 14) return null;

        try {
            // 手电筒
            if (equalsAny(clean, "打开手电筒", "开手电筒", "手电筒打开", "开启手电筒", "手电筒开")) {
                return wrap("control", new JSONObject().put("target", "flashlight").put("action", "on"), "打开手电筒");
            }
            if (equalsAny(clean, "关闭手电筒", "关手电筒", "关掉手电筒", "手电筒关闭", "手电筒关")) {
                return wrap("control", new JSONObject().put("target", "flashlight").put("action", "off"), "关闭手电筒");
            }

            // 媒体播放控制
            if (equalsAny(clean, "下一首", "下一首歌", "切歌", "换一首", "换一首歌", "播放下一首", "切下一首")) {
                return wrap("media_control", new JSONObject().put("op", "next"), "切换下一首");
            }
            if (equalsAny(clean, "上一首", "上一首歌", "播放上一首", "切上一首", "回上一首")) {
                return wrap("media_control", new JSONObject().put("op", "previous"), "切换上一首");
            }
            if (equalsAny(clean, "暂停", "暂停音乐", "暂停播放", "先暂停", "音乐暂停")) {
                return wrap("media_control", new JSONObject().put("op", "pause"), "暂停媒体播放");
            }
            if (equalsAny(clean, "继续播放", "播放音乐", "恢复播放", "继续放歌")) {
                return wrap("media_control", new JSONObject().put("op", "play"), "继续播放媒体");
            }

            // 音量调节
            if (equalsAny(clean, "大声点", "声音大一点", "声音大点", "调大音量", "音量调大", "音量加")) {
                return wrap("control", new JSONObject().put("target", "media_volume").put("action", "up"), "调大媒体音量");
            }
            if (equalsAny(clean, "小声点", "声音小一点", "声音小点", "调小音量", "音量调小", "音量减")) {
                return wrap("control", new JSONObject().put("target", "media_volume").put("action", "down"), "调小媒体音量");
            }
            if (equalsAny(clean, "媒体静音", "静音", "关闭声音")) {
                return wrap("control", new JSONObject().put("target", "media_volume").put("action", "off"), "媒体静音");
            }

            // 电量/设备状态
            if (equalsAny(clean, "还有多少电", "电量多少", "查电量", "看下电量", "看看电量", "手机电量", "手机状态")) {
                return wrap("device_status", new JSONObject(), "查询手机状态");
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    private static Match wrap(String action, JSONObject params, String summary) throws Exception {
        var payload = new JSONObject()
                .put("action", action)
                .put("params", params)
                .put("summary", summary)
                .put("requires_confirm", false);
        return new Match(payload, summary);
    }

    private static boolean equalsAny(String target, String... candidates) {
        for (String c : candidates) {
            if (c.equals(target)) return true;
        }
        return false;
    }
}
