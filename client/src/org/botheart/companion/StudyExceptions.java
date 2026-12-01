package org.botheart.companion;

import java.util.Map;
import java.util.regex.Pattern;

final class StudyExceptions {
    static final Map<String, String> AI = Map.of(
            "com.openai.chatgpt", "ChatGPT", "com.deepseek.chat", "DeepSeek", "com.moonshot.kimichat", "Kimi");
    static final Map<String, String> OTHER = Map.of(
            "com.netease.cloudmusic", "网易云音乐", "org.botheart.companion", "BotHeart 伴侣",
            "com.baidu.homework", "作业帮", "com.tailscale.ipn", "Tailscale");
    private static final Pattern M78_PACKAGE = Pattern.compile("(?:^|[._])m78(?:$|[._])", Pattern.CASE_INSENSITIVE);
    private static final Pattern M78_LABEL = Pattern.compile("^m78(?:$|[^a-z0-9])", Pattern.CASE_INSENSITIVE);

    private StudyExceptions() {}

    static boolean isM78(String packageName, String label) {
        return M78_PACKAGE.matcher(packageName).find() || M78_LABEL.matcher(label.strip()).find();
    }
}
