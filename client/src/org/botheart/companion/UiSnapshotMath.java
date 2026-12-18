package org.botheart.companion;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.List;
import java.util.Locale;

/**
 * 无障碍控件树 v2 坐标归一化、状态指纹与防漂移校验纯逻辑（无 Android 依赖，可独立单测）。
 */
public final class UiSnapshotMath {
    private UiSnapshotMath() {}

    /** 将屏幕像素矩形归一化到 [0, 1000] 整数坐标，解耦不同机型分辨率。 */
    public static int[] toNormalizedBounds(int left, int top, int right, int bottom, int screenW, int screenH) {
        if (screenW <= 0 || screenH <= 0) {
            return new int[]{0, 0, 0, 0};
        }
        int x1 = clamp((int) Math.round(left * 1000.0 / screenW), 0, 1000);
        int y1 = clamp((int) Math.round(top * 1000.0 / screenH), 0, 1000);
        int x2 = clamp((int) Math.round(right * 1000.0 / screenW), 0, 1000);
        int y2 = clamp((int) Math.round(bottom * 1000.0 / screenH), 0, 1000);
        if (x2 < x1) {
            int t = x1;
            x1 = x2;
            x2 = t;
        }
        if (y2 < y1) {
            int t = y1;
            y1 = y2;
            y2 = t;
        }
        return new int[]{x1, y1, x2, y2};
    }

    /** 将 [0, 1000] 归一化坐标转换为屏幕像素坐标。 */
    public static float toPixelCoord(int norm, int screenDim) {
        if (screenDim <= 1) return 0f;
        int c = clamp(norm, 0, 1000);
        return Math.max(1f, Math.min(screenDim - 1f, (float) (c * (screenDim - 1.0) / 1000.0)));
    }

    /** 检查节点 bounds 是否发生超过阈值（默认 5% 归一化屏宽/屏高 = 50 单位）的移位。 */
    public static boolean isBoundsMoved(int[] oldNorm, int[] newNorm, int maxDeltaNorm) {
        if (oldNorm == null || newNorm == null || oldNorm.length < 4 || newNorm.length < 4) {
            return true;
        }
        int oldCx = (oldNorm[0] + oldNorm[2]) / 2;
        int oldCy = (oldNorm[1] + oldNorm[3]) / 2;
        int newCx = (newNorm[0] + newNorm[2]) / 2;
        int newCy = (newNorm[1] + newNorm[3]) / 2;
        return Math.abs(oldCx - newCx) > maxDeltaNorm || Math.abs(oldCy - newCy) > maxDeltaNorm;
    }

    /**
     * 计算稳定页面状态指纹：对包名 + 控件签名（坐标量化到 20 单位）求 SHA-256 前 12 位。
     * 轻微坐标抖动（<20/1000）不会改变指纹，便于云端准确判断操作后页面是否真正变化。
     */
    public static String computeStateHash(String pkg, List<NodeSig> sigs) {
        var sb = new StringBuilder(256);
        sb.append(pkg == null ? "" : pkg.trim()).append('\n');
        if (sigs != null) {
            for (NodeSig s : sigs) {
                if (s == null) continue;
                sb.append(s.cls == null ? "" : s.cls).append('|')
                        .append(s.text == null ? "" : s.text).append('|')
                        .append(s.desc == null ? "" : s.desc).append('|')
                        .append(quantize20(s.x1)).append(',')
                        .append(quantize20(s.y1)).append(',')
                        .append(quantize20(s.x2)).append(',')
                        .append(quantize20(s.y2)).append('\n');
            }
        }
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] digest = md.digest(sb.toString().getBytes(StandardCharsets.UTF_8));
            var hex = new StringBuilder(12);
            for (int i = 0; i < 6 && i < digest.length; i++) {
                hex.append(String.format(Locale.ROOT, "%02x", digest[i] & 0xff));
            }
            return hex.toString();
        } catch (Exception e) {
            return Integer.toHexString(sb.toString().hashCode());
        }
    }

    public static String buildCompactFlags(
            boolean clickable,
            boolean longClickable,
            boolean editable,
            boolean scrollable,
            boolean checked,
            boolean selected,
            boolean focused,
            boolean enabled) {
        var sb = new StringBuilder(16);
        if (clickable) appendFlag(sb, 'c');
        if (longClickable) appendFlag(sb, 'l');
        if (editable) appendFlag(sb, 'e');
        if (scrollable) appendFlag(sb, 's');
        if (checked) appendFlag(sb, 'k');
        if (selected) appendFlag(sb, 'x');
        if (focused) appendFlag(sb, 'f');
        if (!enabled) appendFlag(sb, 'd');
        return sb.toString();
    }

    private static void appendFlag(StringBuilder sb, char c) {
        if (sb.length() > 0) sb.append(',');
        sb.append(c);
    }

    private static int quantize20(int v) {
        return Math.round(clamp(v, 0, 1000) / 20.0f) * 20;
    }

    private static int clamp(int v, int lo, int hi) {
        return Math.max(lo, Math.min(hi, v));
    }

    public record NodeSig(String cls, String text, String desc, int x1, int y1, int x2, int y2) {}
}
