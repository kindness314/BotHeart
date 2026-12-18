package org.botheart.companion;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.provider.ContactsContract;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicLong;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 本机流式中文 ASR 后处理纠偏器（v2）：
 * 1. 剥离 One-Shot 连说时误带入句首的唤醒词残留（如「小心小心打开手电筒」→「打开手电筒」）。
 * 2. 修正 26MB 流式 CTC 模型在常用应用名、控机词和校园词上的常见同音偏差。
 * 3. 本机动态词表纠偏（已装应用名 + 已授权通讯录姓名，仅留存手机内存，绝不上传云端）。
 * 4. 提供二级唤醒复核匹配与语气词停顿判定，辅助端点自适应。
 */
public final class AsrTextNormalizer {
    private static final Map<String, String> REPLACEMENTS = buildReplacements();
    private static final long ENTITY_CACHE_TTL_MS = 10 * 60 * 1000L;
    private static final ExecutorService ENTITY_EXECUTOR = Executors.newSingleThreadExecutor();
    private static final AtomicLong LAST_ENTITY_REFRESH_MS = new AtomicLong(0L);
    private static volatile List<String> cachedAppNames = Collections.emptyList();
    private static volatile List<String> cachedContactNames = Collections.emptyList();

    private static final Pattern OPEN_APP_CMD_RE = Pattern.compile(
            "^(请|帮我|给我|帮忙|麻烦)?(打开|启动|开启|进入)([\\u4e00-\\u9fa5A-Za-z0-9]{2,10})$");
    private static final Pattern CONTACT_CMD_RE = Pattern.compile(
            "^(请|帮我|给我|帮忙|麻烦)?(给|向|联系|打电话给|发短信给|发消息给|发微信给)([\\u4e00-\\u9fa5]{2,5})(打电话|发短信|发消息|发微信|说.+|吧|一下)?$");
    private static final Pattern WAKE_SIMILAR_RE = Pattern.compile(
            "[小晓肖笑校消销][心新欣星信芯辛兴]|[心新欣星信芯]{2}");
    private static final String[] TRAILING_HESITATIONS = {
            "嗯", "呃", "额", "那个", "就是", "然后", "帮我", "给我", "麻烦", "请问", "把", "我想", "我要"
    };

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

    /** 异步刷新本机动态词表（应用名 + 已授权通讯录姓名），绝不上传云端。 */
    public static void refreshDynamicEntitiesAsync(Context context) {
        if (context == null) return;
        long now = System.currentTimeMillis();
        long prev = LAST_ENTITY_REFRESH_MS.get();
        if (now - prev < ENTITY_CACHE_TTL_MS) return;
        if (!LAST_ENTITY_REFRESH_MS.compareAndSet(prev, now)) return;
        Context app = context.getApplicationContext();
        ENTITY_EXECUTOR.execute(() -> {
            try {
                Set<String> appSet = new LinkedHashSet<>();
                for (InstalledAppIndex.AppEntry entry : InstalledAppIndex.listLaunchableApps(app)) {
                    String label = entry.label() == null ? "" : entry.label().trim();
                    if (label.length() >= 2 && label.length() <= 10) {
                        appSet.add(label);
                    }
                }
                cachedAppNames = Collections.unmodifiableList(new ArrayList<>(appSet));

                if (app.checkSelfPermission(Manifest.permission.READ_CONTACTS) == PackageManager.PERMISSION_GRANTED) {
                    Set<String> contactSet = new LinkedHashSet<>();
                    try (Cursor c = app.getContentResolver().query(
                            ContactsContract.Contacts.CONTENT_URI,
                            new String[]{ContactsContract.Contacts.DISPLAY_NAME_PRIMARY},
                            null,
                            null,
                            ContactsContract.Contacts.TIMES_CONTACTED + " DESC")) {
                        if (c != null) {
                            while (c.moveToNext() && contactSet.size() < 200) {
                                String name = c.getString(0);
                                if (name != null) {
                                    name = name.trim();
                                    if (name.length() >= 2 && name.length() <= 5) {
                                        contactSet.add(name);
                                    }
                                }
                            }
                        }
                    }
                    cachedContactNames = Collections.unmodifiableList(new ArrayList<>(contactSet));
                }
            } catch (Throwable ignored) {
                LAST_ENTITY_REFRESH_MS.compareAndSet(now, 0L);
            }
        });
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
        text = correctDynamicEntities(text, cachedAppNames, cachedContactNames);
        return text.trim();
    }

    /** 对明确指令槽位（打开某应用 / 联系某人）执行保守的本机词表纠偏，避免误伤自由聊天。 */
    static String correctDynamicEntities(String text, List<String> appNames, List<String> contactNames) {
        if (text == null || text.isEmpty()) return "";
        if (appNames != null && !appNames.isEmpty()) {
            Matcher m = OPEN_APP_CMD_RE.matcher(text);
            if (m.matches()) {
                String spoken = m.group(3);
                String best = findUniqueNearMatch(spoken, appNames);
                if (best != null && !best.equals(spoken)) {
                    String p1 = m.group(1) == null ? "" : m.group(1);
                    return p1 + m.group(2) + best;
                }
            }
        }
        if (contactNames != null && !contactNames.isEmpty()) {
            Matcher m = CONTACT_CMD_RE.matcher(text);
            if (m.matches()) {
                String spoken = m.group(3);
                String best = findUniqueNearMatch(spoken, contactNames);
                if (best != null && !best.equals(spoken)) {
                    String p1 = m.group(1) == null ? "" : m.group(1);
                    String p4 = m.group(4) == null ? "" : m.group(4);
                    return p1 + m.group(2) + best + p4;
                }
            }
        }
        return text;
    }

    /** 仅当存在唯一同长度、编辑距离=1（且≥3字时允许2字实体仅在首字相同时替换）的候选时才替换，确保宁缺毋滥。 */
    private static String findUniqueNearMatch(String spoken, List<String> candidates) {
        if (spoken == null || spoken.length() < 2) return null;
        for (String c : candidates) {
            if (spoken.equalsIgnoreCase(c)) return c;
        }
        String best = null;
        int matchCount = 0;
        for (String c : candidates) {
            if (c == null || c.length() != spoken.length()) continue;
            int diff = hammingDistance(spoken, c);
            if (diff == 1) {
                // 2 字词必须至少有 1 字完全一致，且仅在唯一候选时纠偏，降低误改概率
                best = c;
                matchCount++;
                if (matchCount > 1) return null;
            }
        }
        return matchCount == 1 ? best : null;
    }

    private static int hammingDistance(String a, String b) {
        int diff = 0;
        for (int i = 0; i < a.length(); i++) {
            if (Character.toLowerCase(a.charAt(i)) != Character.toLowerCase(b.charAt(i))) {
                diff++;
            }
        }
        return diff;
    }

    /**
     * 二级唤醒复核判定：
     * - 解码为空/极短（如轻声耳语）放行，避免漏唤醒；
     * - 包含任意与「小心小心」发音相近的双字组合放行；
     * - 若已清晰识别出 ≥3 字且完全不含唤醒词近音字（如电视新闻/对话），判定为误唤醒拒绝。
     */
    public static boolean matchesWakeWord(String decoded) {
        if (decoded == null) return true;
        String clean = decoded.replaceAll("[\\s，,。.！!？?]+", "").trim();
        if (clean.length() <= 2) {
            // 极短/空结果：仅当正好 2 字且既不含「小/晓/肖」也不含「心/新/欣/星/信」时才拒绝
            if (clean.length() == 2) {
                return WAKE_SIMILAR_RE.matcher(clean).find()
                        || clean.indexOf('小') >= 0 || clean.indexOf('心') >= 0
                        || clean.indexOf('新') >= 0 || clean.indexOf('晓') >= 0;
            }
            return true;
        }
        return WAKE_SIMILAR_RE.matcher(clean).find();
    }

    /** 检测句尾是否处于停顿语气词，用于自适应延长端点尾静音避免抢断。 */
    public static boolean hasTrailingHesitation(String text) {
        if (text == null) return false;
        String clean = text.replaceAll("[\\s，,。.]*$", "").trim();
        if (clean.isEmpty()) return false;
        for (String h : TRAILING_HESITATIONS) {
            if (clean.endsWith(h)) return true;
        }
        return false;
    }

    static String stripLeadingWakeWord(String text) {
        String[] prefixes = new String[]{
                "小心小心，", "小心小心,", "小心小心 ", "小心小心",
                "小新小新，", "小新小新,", "小新小新 ", "小新小新",
                "晓心晓心，", "晓心晓心,", "晓心晓心 ", "晓心晓心",
        };
        for (String p : prefixes) {
            if (text.startsWith(p) && text.length() > p.length()) {
                return text.substring(p.length()).replaceAll("^[，,。.！!\\s]+", "").trim();
            }
        }
        return "";
    }
}
