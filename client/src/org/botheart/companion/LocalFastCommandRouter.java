package org.botheart.companion;

import android.content.Context;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.json.JSONObject;

/**
 * 本机毫秒级直通快路径路由（v2 · 模板+槽位轻量意图解析，断网/弱网/电梯内同样可用）。
 * 严格约束：
 * 1. 仅匹配完全无歧义的纯硬件/媒体/电量/音量百分比/倒计时/闹钟/打开已装应用短指令；
 * 2. 遇到疑问句或长语义直接返回 null 交给云端「心」，绝不截胡正常聊天。
 */
public final class LocalFastCommandRouter {
    public record Match(JSONObject actionPayload, String summary) {}

    private static final Pattern VOL_PCT_RE = Pattern.compile(
            "^(媒体)?(音量|声音)(调到|调至|设为|设置为|改成|开到)(一半|最大|最小|[零一二两三四五六七八九十百0-9]{1,4})(%|％|成)?$");
    private static final Pattern TIMER_RE = Pattern.compile(
            "^(设一个?|定一个?|开一个?|来一个?)?([零一二两三四五六七八九十百0-9]{1,4}|半)(个)?(小时|钟头|分钟|分|秒钟|秒)(后|以后|之后)?(的)?(倒计时|提醒我?|叫我|闹钟)?(.*)$");
    private static final Pattern ALARM_RE = Pattern.compile(
            "^(设一个?|定一个?|来一个?)?(早上|上午|中午|下午|晚上|今晚)?([零一二两三四五六七八九十0-9]{1,3})[点时:：](半|一刻|三刻|[零一二两三四五六七八九十0-9]{1,3})?(分)?(的)?闹钟(.*)?$");
    private static final Pattern OPEN_APP_RE = Pattern.compile(
            "^(打开|启动|开启)([\\u4e00-\\u9fa5A-Za-z0-9]{2,10})$");

    private LocalFastCommandRouter() {}

    public static Match tryMatch(String rawText) {
        return tryMatch(null, rawText);
    }

    public static Match tryMatch(Context context, String rawText) {
        if (rawText == null) return null;
        String trimmed = rawText.trim();
        if (trimmed.isEmpty() || trimmed.length() > 26) return null;
        // 含明显问答/聊天意图词直接放过给云端
        if (trimmed.contains("为什么") || trimmed.contains("怎么") || trimmed.contains("吗")
                || trimmed.contains("能不能") || trimmed.contains("可以吗") || trimmed.contains("什么")
                || trimmed.contains("告诉") || trimmed.contains("聊")) {
            return null;
        }
        String clean = trimmed
                .replaceAll("[，,。.！!？?\\s]+", "")
                .replaceAll("^(请|帮我|给我|帮忙|麻烦|把)", "");
        if (clean.isEmpty() || clean.length() > 22) return null;

        try {
            // 1. 手电筒
            if (equalsAny(clean, "打开手电筒", "开手电筒", "手电筒打开", "开启手电筒", "手电筒开")) {
                return wrap("control", new JSONObject().put("target", "flashlight").put("action", "on"), "打开手电筒");
            }
            if (equalsAny(clean, "关闭手电筒", "关手电筒", "关掉手电筒", "手电筒关闭", "手电筒关")) {
                return wrap("control", new JSONObject().put("target", "flashlight").put("action", "off"), "关闭手电筒");
            }

            // 2. 媒体播放控制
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

            // 3. 音量相对调节 + 百分比槽位
            if (equalsAny(clean, "大声点", "声音大一点", "声音大点", "调大音量", "音量调大", "音量加")) {
                return wrap("control", new JSONObject().put("target", "media_volume").put("action", "up"), "调大媒体音量");
            }
            if (equalsAny(clean, "小声点", "声音小一点", "声音小点", "调小音量", "音量调小", "音量减")) {
                return wrap("control", new JSONObject().put("target", "media_volume").put("action", "down"), "调小媒体音量");
            }
            if (equalsAny(clean, "媒体静音", "静音", "关闭声音")) {
                return wrap("control", new JSONObject().put("target", "media_volume").put("action", "off"), "媒体静音");
            }
            Match volMatch = tryParseVolumePercent(clean);
            if (volMatch != null) return volMatch;

            // 4. 电量/设备状态
            if (equalsAny(clean, "还有多少电", "电量多少", "查电量", "看下电量", "看看电量", "手机电量", "手机状态")) {
                return wrap("device_status", new JSONObject(), "查询手机状态");
            }

            // 5. 倒计时 / X分钟后提醒
            Match timerMatch = tryParseTimer(clean);
            if (timerMatch != null) return timerMatch;

            // 6. 单次闹钟（如：明早七点半叫我起床 / 设个8点15的闹钟）
            Match alarmMatch = tryParseAlarm(clean);
            if (alarmMatch != null) return alarmMatch;

            // 7. 打开已安装应用（仅在非锁屏且本机确有对应安装应用时匹配，绝不误截胡）
            if (context != null && !PhoneActionExecutor.isDeviceLocked(context)) {
                Matcher openM = OPEN_APP_RE.matcher(clean);
                if (openM.matches()) {
                    String candidate = openM.group(2);
                    InstalledAppIndex.AppEntry entry = InstalledAppIndex.resolveApp(context, candidate, "");
                    if (entry != null) {
                        return wrap("open_app",
                                new JSONObject().put("app_name", entry.label()).put("package_name", entry.packageName()),
                                "打开「" + entry.label() + "」");
                    }
                }
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    private static Match tryParseVolumePercent(String clean) throws Exception {
        Matcher m = VOL_PCT_RE.matcher(clean);
        if (!m.matches()) return null;
        String valToken = m.group(4);
        String unit = m.group(5) == null ? "" : m.group(5);
        int pct;
        if ("一半".equals(valToken)) {
            pct = 50;
        } else if ("最大".equals(valToken)) {
            pct = 100;
        } else if ("最小".equals(valToken)) {
            pct = 0;
        } else {
            int parsed = parseCnOrArabicInt(valToken);
            if (parsed < 0) return null;
            if ("成".equals(unit) && parsed <= 10) {
                pct = parsed * 10;
            } else {
                pct = parsed;
            }
        }
        if (pct < 0 || pct > 100) return null;
        return wrap("control",
                new JSONObject().put("target", "media_volume").put("action", "set").put("value", pct),
                "媒体音量设为 " + pct + "%");
    }

    private static Match tryParseTimer(String clean) throws Exception {
        Matcher m = TIMER_RE.matcher(clean);
        if (!m.matches()) return null;
        String numToken = m.group(2);
        String unit = m.group(4);
        String afterWord = m.group(5) == null ? "" : m.group(5);
        String trigger = m.group(7) == null ? "" : m.group(7);
        String tail = m.group(8) == null ? "" : m.group(8).trim();
        // 必须包含「倒计时/提醒/叫我/闹钟」或「后/之后」之一，避免把普通时间短语误判成倒计时
        if (trigger.isEmpty() && afterWord.isEmpty()) return null;
        int totalSec;
        if ("半".equals(numToken)) {
            totalSec = switch (unit) {
                case "小时", "钟头" -> 1800;
                case "分钟", "分" -> 30;
                default -> -1;
            };
        } else {
            int val = parseCnOrArabicInt(numToken);
            if (val <= 0) return null;
            totalSec = switch (unit) {
                case "小时", "钟头" -> val * 3600;
                case "分钟", "分" -> val * 60;
                case "秒钟", "秒" -> val;
                default -> -1;
            };
        }
        if (totalSec <= 0 || totalSec > 86400) return null;
        String label = tail.length() > 24 ? tail.substring(0, 24) : tail;
        var params = new JSONObject().put("seconds", totalSec).put("skip_ui", true);
        if (!label.isEmpty()) params.put("message", label);
        return wrap("set_timer", params, "启动 " + PhoneActionExecutor.formatDuration(totalSec) + " 倒计时");
    }

    private static Match tryParseAlarm(String clean) throws Exception {
        Matcher m = ALARM_RE.matcher(clean);
        if (!m.matches()) return null;
        String period = m.group(2) == null ? "" : m.group(2);
        int hour = parseCnOrArabicInt(m.group(3));
        if (hour < 0 || hour > 23) return null;
        String minToken = m.group(4) == null ? "" : m.group(4);
        int minute;
        if (minToken.isEmpty()) {
            minute = 0;
        } else if ("半".equals(minToken)) {
            minute = 30;
        } else if ("一刻".equals(minToken)) {
            minute = 15;
        } else if ("三刻".equals(minToken)) {
            minute = 45;
        } else {
            minute = parseCnOrArabicInt(minToken);
        }
        if (minute < 0 || minute > 59) return null;
        if ((period.contains("下午") || period.contains("晚上") || period.contains("今晚")) && hour >= 1 && hour <= 11) {
            hour += 12;
        } else if (period.contains("中午") && hour >= 1 && hour <= 4) {
            hour += 12;
        }
        String msg = m.group(7) == null ? "" : m.group(7).trim();
        var params = new JSONObject()
                .put("hour", hour)
                .put("minute", minute)
                .put("skip_ui", true);
        if (!msg.isEmpty()) params.put("message", msg);
        return wrap("set_alarm", params, String.format("设置 %02d:%02d 闹钟", hour, minute));
    }

    static int parseCnOrArabicInt(String token) {
        if (token == null || token.isEmpty()) return -1;
        if (token.matches("^[0-9]+$")) {
            try {
                return Integer.parseInt(token);
            } catch (NumberFormatException ignored) {
                return -1;
            }
        }
        int total = 0;
        int current = 0;
        boolean sawDigit = false;
        for (int i = 0; i < token.length(); i++) {
            char c = token.charAt(i);
            int d = cnDigit(c);
            if (d >= 0) {
                current = d;
                sawDigit = true;
            } else if (c == '十') {
                total += (sawDigit ? current : 1) * 10;
                current = 0;
                sawDigit = false;
            } else if (c == '百') {
                total += (sawDigit ? current : 1) * 100;
                current = 0;
                sawDigit = false;
            } else {
                return -1;
            }
        }
        return total + (sawDigit ? current : 0);
    }

    private static int cnDigit(char c) {
        return switch (c) {
            case '零', '〇' -> 0;
            case '一' -> 1;
            case '二', '两' -> 2;
            case '三' -> 3;
            case '四' -> 4;
            case '五' -> 5;
            case '六' -> 6;
            case '七' -> 7;
            case '八' -> 8;
            case '九' -> 9;
            default -> -1;
        };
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
