package org.botheart.companion;

import java.util.LinkedHashMap;
import java.util.Map;

/**
 * 本机流式中文 ASR 后处理纠偏器：
 * 1. 剥离 One-Shot 连说时误带入句首的唤醒词残留（如「小心小心打开手电筒」→「打开手电筒」）。
 * 2. 修正 20MB 流式 CTC 模型在常用应用名、控机词和校园词上的常见同音偏差。
 */
public final class AsrTextNormalizer {
    private static final Map<String, String> REPLACEMENTS = buildReplacements();

    private AsrTextNormalizer() {}

    private static Map<String, String> buildReplacements() {
        var map = new LinkedHashMap<String, String>();
        // 常用 App 与品牌专有名词
        map.put("高得地图", "高德地图");
        map.put("搞得地图", "高德地图");
        map.put("高德地土", "高德地图");
        map.put("学习同", "学习通");
        map.put("学习痛", "学习通");
        map.put("学习铜", "学习通");
        map.put("超新学习通", "超星学习通");
        map.put("明日放舟", "明日方舟");
        map.put("明日方洲", "明日方舟");
        map.put("明日方州", "明日方舟");
        map.put("必理必理", "哔哩哔哩");
        map.put("比里比里", "哔哩哔哩");
        map.put("比利比利", "哔哩哔哩");
        map.put("网易云音约", "网易云音乐");
        map.put("网易云应月", "网易云音乐");
        map.put("支付包", "支付宝");
        map.put("直付宝", "支付宝");
        map.put("豆音", "抖音");
        map.put("陡音", "抖音");
        map.put("美团外买", "美团外卖");
        map.put("小红树", "小红书");
        // 高频控机词
        map.put("手电同", "手电筒");
        map.put("手电痛", "手电筒");
        map.put("手电统", "手电筒");
        map.put("闹中", "闹钟");
        map.put("闹终", "闹钟");
        map.put("倒计是", "倒计时");
        map.put("倒记时", "倒计时");
        map.put("无扰模式", "勿扰模式");
        map.put("物扰模式", "勿扰模式");
        map.put("计算起", "计算器");
        map.put("计算气", "计算器");
        // 语境限定词
        map.put("打开微星", "打开微信");
        map.put("发微星", "发微信");
        map.put("烟大课表", "燕大课表");
        map.put("烟大考试", "燕大考试");
        map.put("烟大日程", "燕大日程");
        map.put("烟大教务", "燕大教务");
        return map;
    }

    public static String normalize(String raw) {
        if (raw == null) return "";
        String text = raw.trim();
        if (text.isEmpty()) return "";

        // 剥离 One-Shot 连说时句首的「小心小心」残留（仅当后面紧跟有效指令时才剥离）
        String stripped = stripLeadingWakeWord(text);
        if (!stripped.isEmpty()) {
            text = stripped;
        }

        for (var entry : REPLACEMENTS.entrySet()) {
            if (text.contains(entry.getKey())) {
                text = text.replace(entry.getKey(), entry.getValue());
            }
        }
        // 仅在短切歌指令语境下替换「下一手/上一手」，避免误改棋局等正常语义
        if (text.length() <= 6) {
            if (text.equals("下一手") || text.equals("切下一手") || text.equals("放下一手") || text.equals("下一首歌")) {
                text = text.replace("下一手", "下一首");
            } else if (text.equals("上一手") || text.equals("切上一手") || text.equals("放上一手") || text.equals("上一首歌")) {
                text = text.replace("上一手", "上一首");
            }
        }
        return text.trim();
    }

    static String stripLeadingWakeWord(String text) {
        String[] prefixes = new String[]{
                "小心小心，", "小心小心,", "小心小心 ", "小心小心",
                "小新小新，", "小新小新,", "小新小新 ", "小新小新",
        };
        for (String p : prefixes) {
            if (text.startsWith(p) && text.length() > p.length()) {
                return text.substring(p.length()).replaceAll("^[，,。.！!\\s]+", "").trim();
            }
        }
        return "";
    }
}
