package org.botheart.companion;

import android.app.assist.AssistStructure;
import android.content.ComponentName;
import android.content.Context;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.text.InputType;
import java.io.ByteArrayOutputStream;
import java.util.LinkedHashSet;
import java.util.Locale;
import java.util.Set;

/**
 * 从系统 AssistStructure 与截图中按需提取受控屏幕上下文。
 * 安全约束：严格跳过密码输入框与敏感凭据字段，限制文本深度与总长，压缩截图到合理字节上限。
 */
public final class ScreenContextExtractor {
    private static final int MAX_DEPTH = 32;
    private static final int MAX_NODES = 1200;
    private static final int MAX_CHARS = 3500;
    private static final int MAX_SCREENSHOT_DIM = 1080;
    private static final int MAX_SCREENSHOT_BYTES = 380 * 1024;

    private static final String[] SCREEN_TRIGGER_KEYWORDS = {
            "看屏幕", "看看屏幕", "看一眼", "帮我看", "看看这个", "当前页面",
            "这页", "这个页面", "屏幕上", "上面写", "翻译这", "翻译一下",
            "总结这", "总结一下", "截屏", "截图", "读一下屏幕", "这是什么"
    };

    public record ExtractedScreen(String appLabel, String packageName, String text) {
        public boolean hasContent() {
            return text != null && !text.isBlank();
        }
    }

    private ScreenContextExtractor() {}

    public static ExtractedScreen extract(Context context, AssistStructure structure) {
        if (structure == null) return new ExtractedScreen("", "", "");
        String pkg = "";
        ComponentName component = structure.getActivityComponent();
        if (component != null && component.getPackageName() != null) {
            pkg = component.getPackageName();
        }
        String appLabel = resolveAppLabel(context, pkg);
        var lines = new LinkedHashSet<String>();
        int[] visited = new int[]{0};
        int windowCount = Math.min(structure.getWindowNodeCount(), 4);
        for (int i = 0; i < windowCount; i++) {
            AssistStructure.WindowNode win = structure.getWindowNodeAt(i);
            if (win == null) continue;
            CharSequence title = win.getTitle();
            if (title != null && title.length() > 0 && !title.toString().startsWith("com.")) {
                addLine(lines, title.toString());
            }
            walkNode(win.getRootViewNode(), 0, visited, lines);
        }
        var sb = new StringBuilder();
        if (!appLabel.isEmpty() || !pkg.isEmpty()) {
            sb.append("当前应用：").append(appLabel.isEmpty() ? pkg : appLabel);
            if (!pkg.isEmpty() && !pkg.equals(appLabel)) {
                sb.append(" (").append(pkg).append(")");
            }
            sb.append('\n');
        }
        for (String line : lines) {
            if (sb.length() + line.length() + 1 > MAX_CHARS) {
                int remain = MAX_CHARS - sb.length();
                if (remain > 16) sb.append(line, 0, remain - 1).append('…');
                break;
            }
            sb.append(line).append('\n');
        }
        return new ExtractedScreen(appLabel, pkg, sb.toString().trim());
    }

    private static void walkNode(
            AssistStructure.ViewNode node, int depth, int[] visited, Set<String> lines) {
        if (node == null || depth > MAX_DEPTH || visited[0] >= MAX_NODES) return;
        visited[0]++;
        if (node.getVisibility() != android.view.View.VISIBLE) return;
        if (isSensitiveNode(node)) return;

        CharSequence text = node.getText();
        if (text != null && text.length() > 0) {
            addLine(lines, text.toString());
        } else {
            CharSequence desc = node.getContentDescription();
            if (desc != null && desc.length() > 0) {
                addLine(lines, desc.toString());
            }
        }
        int childCount = node.getChildCount();
        for (int i = 0; i < childCount && visited[0] < MAX_NODES; i++) {
            walkNode(node.getChildAt(i), depth + 1, visited, lines);
        }
    }

    static boolean isSensitiveNode(AssistStructure.ViewNode node) {
        int inputType = node.getInputType();
        if (inputType != 0) {
            int cls = inputType & InputType.TYPE_MASK_CLASS;
            int variation = inputType & InputType.TYPE_MASK_VARIATION;
            if (cls == InputType.TYPE_CLASS_TEXT && (
                    variation == InputType.TYPE_TEXT_VARIATION_PASSWORD
                            || variation == InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
                            || variation == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD)) {
                return true;
            }
            if (cls == InputType.TYPE_CLASS_NUMBER
                    && variation == InputType.TYPE_NUMBER_VARIATION_PASSWORD) {
                return true;
            }
        }
        String idEntry = node.getIdEntry();
        if (idEntry != null) {
            String lower = idEntry.toLowerCase(Locale.ROOT);
            if (lower.contains("password") || lower.contains("passwd") || lower.contains("pwd")
                    || lower.contains("pin_code") || lower.contains("cvv") || lower.contains("otp")) {
                return true;
            }
        }
        String hint = node.getHint();
        if (hint != null) {
            String lower = hint.toLowerCase(Locale.ROOT);
            if (lower.contains("密码") || lower.contains("password") || lower.contains("支付码")
                    || lower.contains("验证码")) {
                return true;
            }
        }
        return false;
    }

    private static void addLine(Set<String> lines, String raw) {
        if (raw == null) return;
        String clean = raw.replaceAll("[\\r\\n\\t]+", " ").replaceAll(" {2,}", " ").trim();
        if (clean.isEmpty() || clean.length() > 300) return;
        lines.add(clean);
    }

    private static String resolveAppLabel(Context context, String packageName) {
        if (context == null || packageName == null || packageName.isEmpty()) return "";
        try {
            PackageManager pm = context.getPackageManager();
            var info = pm.getApplicationInfo(packageName, 0);
            CharSequence label = pm.getApplicationLabel(info);
            return label == null ? "" : label.toString().trim();
        } catch (Exception ignored) {
            return "";
        }
    }

    public static byte[] compressScreenshot(Bitmap source) {
        if (source == null || source.isRecycled() || source.getWidth() <= 0 || source.getHeight() <= 0) {
            return null;
        }
        int w = source.getWidth();
        int h = source.getHeight();
        int maxSide = Math.max(w, h);
        Bitmap scaled = source;
        boolean created = false;
        if (maxSide > MAX_SCREENSHOT_DIM) {
            float ratio = (float) MAX_SCREENSHOT_DIM / (float) maxSide;
            int nw = Math.max(1, Math.round(w * ratio));
            int nh = Math.max(1, Math.round(h * ratio));
            scaled = Bitmap.createScaledBitmap(source, nw, nh, true);
            created = (scaled != source);
        }
        try {
            int[] qualities = new int[]{76, 60, 45};
            byte[] best = null;
            for (int q : qualities) {
                var out = new ByteArrayOutputStream();
                scaled.compress(Bitmap.CompressFormat.JPEG, q, out);
                best = out.toByteArray();
                if (best.length <= MAX_SCREENSHOT_BYTES) {
                    return best;
                }
            }
            return best;
        } finally {
            if (created && !scaled.isRecycled()) {
                scaled.recycle();
            }
        }
    }

    public static boolean shouldAutoAttachScreen(String userText) {
        if (userText == null || userText.isBlank()) return false;
        String normalized = userText.trim().toLowerCase(Locale.ROOT);
        for (String kw : SCREEN_TRIGGER_KEYWORDS) {
            if (normalized.contains(kw)) return true;
        }
        return false;
    }
}
