package org.botheart.companion;

import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.RectF;
import android.util.Base64;
import java.io.ByteArrayOutputStream;
import java.util.List;

/**
 * Set-of-Mark（SoM）视觉标注器（Phase 2）：
 * 将当帧可交互无障碍控件的 #index 与边界框直接绘制到内存缩放后的 JPEG 图像上，
 * 供多步 Phone Agent 在 WebView/Flutter/小程序等无障碍盲区精准定位。
 * 安全约束：全程纯内存编码，绝不落盘，绘制完毕立即回收中间 Bitmap。
 */
public final class ScreenshotSom {
    private static final int MAX_LONG_EDGE = 1280;
    private static final int JPEG_QUALITY = 70;
    private static final int MAX_SOM_BYTES = 260 * 1024;

    private static final int[] PALETTE = {
            Color.rgb(220, 38, 38),   // 红
            Color.rgb(37, 99, 235),   // 蓝
            Color.rgb(5, 150, 105),   // 绿
            Color.rgb(217, 119, 6),   // 琥珀
            Color.rgb(124, 58, 237),  // 紫
    };

    private ScreenshotSom() {}

    public static String annotateAndEncodeBase64(
            Bitmap source,
            List<HeartAccessibilityService.SnapshotNode> nodes,
            int screenW,
            int screenH) {
        if (source == null || source.isRecycled() || source.getWidth() <= 0 || source.getHeight() <= 0) {
            return "";
        }
        int srcW = source.getWidth();
        int srcH = source.getHeight();
        float scale = 1.0f;
        int longEdge = Math.max(srcW, srcH);
        if (longEdge > MAX_LONG_EDGE) {
            scale = (float) MAX_LONG_EDGE / longEdge;
        }
        int dstW = Math.max(1, Math.round(srcW * scale));
        int dstH = Math.max(1, Math.round(srcH * scale));

        Bitmap canvasBmp = Bitmap.createScaledBitmap(source, dstW, dstH, true);
        try {
            if (!canvasBmp.isMutable()) {
                Bitmap copy = canvasBmp.copy(Bitmap.Config.ARGB_8888, true);
                if (canvasBmp != source) canvasBmp.recycle();
                canvasBmp = copy;
            }
            if (canvasBmp == null) return "";

            Canvas canvas = new Canvas(canvasBmp);
            float sx = screenW > 0 ? ((float) dstW / screenW) : scale;
            float sy = screenH > 0 ? ((float) dstH / screenH) : scale;

            Paint boxPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
            boxPaint.setStyle(Paint.Style.STROKE);
            boxPaint.setStrokeWidth(Math.max(2f, dstW / 360f));

            Paint tagBg = new Paint(Paint.ANTI_ALIAS_FLAG);
            tagBg.setStyle(Paint.Style.FILL);

            Paint tagText = new Paint(Paint.ANTI_ALIAS_FLAG);
            tagText.setColor(Color.WHITE);
            tagText.setFakeBoldText(true);
            tagText.setTextSize(Math.max(18f, dstW / 42f));

            if (nodes != null) {
                for (HeartAccessibilityService.SnapshotNode node : nodes) {
                    if (node == null || node.sensitiveField()) continue;
                    if (!node.clickable() && !node.editable()) continue;
                    var r = node.boundsPx();
                    if (r == null || r.width() <= 0 || r.height() <= 0) continue;

                    float l = Math.max(0f, r.left * sx);
                    float t = Math.max(0f, r.top * sy);
                    float ri = Math.min(dstW - 1f, r.right * sx);
                    float b = Math.min(dstH - 1f, r.bottom * sy);
                    if (ri - l < 4f || b - t < 4f) continue;

                    int color = PALETTE[node.index() % PALETTE.length];
                    boxPaint.setColor(color);
                    canvas.drawRect(l, t, ri, b, boxPaint);

                    String label = "#" + node.index();
                    float tw = tagText.measureText(label);
                    float th = tagText.getTextSize();
                    float pad = 4f;
                    float bgLeft = Math.min(l, Math.max(0f, dstW - tw - pad * 2));
                    float bgTop = Math.max(0f, t - th - pad * 2);
                    if (bgTop <= 1f) bgTop = t;
                    RectF badge = new RectF(bgLeft, bgTop, bgLeft + tw + pad * 2, bgTop + th + pad * 1.6f);
                    tagBg.setColor(color);
                    canvas.drawRoundRect(badge, 6f, 6f, tagBg);
                    canvas.drawText(label, bgLeft + pad, bgTop + th + pad * 0.2f, tagText);
                }
            }

            var out = new ByteArrayOutputStream();
            int quality = JPEG_QUALITY;
            canvasBmp.compress(Bitmap.CompressFormat.JPEG, quality, out);
            if (out.size() > MAX_SOM_BYTES) {
                out.reset();
                canvasBmp.compress(Bitmap.CompressFormat.JPEG, 52, out);
            }
            if (out.size() > MAX_SOM_BYTES) {
                return "";
            }
            return Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP);
        } catch (Throwable ignored) {
            return "";
        } finally {
            if (canvasBmp != null && canvasBmp != source && !canvasBmp.isRecycled()) {
                canvasBmp.recycle();
            }
        }
    }
}
