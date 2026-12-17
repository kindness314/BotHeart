package org.botheart.companion;

import android.graphics.Canvas;
import android.graphics.ColorFilter;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.PixelFormat;
import android.graphics.Rect;
import android.graphics.RectF;
import android.graphics.drawable.Drawable;

/**
 * 语音助理浮层统一矢量图标集：统一 1.85dp 描边、圆角端点，复用到期画笔与路径，避免绘制期频繁分配对象。
 */
final class AssistantIcons {
    enum Kind {
        MIC,
        STOP,
        SEND,
        CAMERA,
        SPEAKER_ON,
        SPEAKER_OFF,
        AUTO_LOOP,
        OPEN_CHAT,
        CLOSE
    }

    private AssistantIcons() {}

    static Drawable create(Kind kind, int color, float density) {
        return new VectorDrawable(kind, color, density);
    }

    private static final class VectorDrawable extends Drawable {
        private final Kind kind;
        private final Paint stroke;
        private final Paint fill;
        private final RectF tmpRect = new RectF();
        private final Path tmpPath = new Path();

        VectorDrawable(Kind kind, int color, float density) {
            this.kind = kind;
            this.stroke = new Paint(Paint.ANTI_ALIAS_FLAG);
            this.stroke.setColor(color);
            this.stroke.setStyle(Paint.Style.STROKE);
            this.stroke.setStrokeWidth(1.85f * density);
            this.stroke.setStrokeCap(Paint.Cap.ROUND);
            this.stroke.setStrokeJoin(Paint.Join.ROUND);

            this.fill = new Paint(Paint.ANTI_ALIAS_FLAG);
            this.fill.setColor(color);
            this.fill.setStyle(Paint.Style.FILL);
        }

        @Override
        public void draw(Canvas c) {
            Rect b = getBounds();
            float w = b.width();
            float h = b.height();
            float size = Math.min(w, h);
            if (size <= 0f) return;
            float cx = b.exactCenterX();
            float cy = b.exactCenterY();
            float u = size / 24f; // 24x24 viewport coordinate unit
            float ox = cx - 12f * u;
            float oy = cy - 12f * u;

            switch (kind) {
                case MIC -> drawMic(c, ox, oy, u);
                case STOP -> drawStop(c, ox, oy, u);
                case SEND -> drawSend(c, ox, oy, u);
                case CAMERA -> drawCamera(c, ox, oy, u);
                case SPEAKER_ON -> drawSpeaker(c, ox, oy, u, false);
                case SPEAKER_OFF -> drawSpeaker(c, ox, oy, u, true);
                case AUTO_LOOP -> drawAutoLoop(c, ox, oy, u);
                case OPEN_CHAT -> drawOpenChat(c, ox, oy, u);
                case CLOSE -> drawClose(c, ox, oy, u);
            }
        }

        private void drawMic(Canvas c, float ox, float oy, float u) {
            tmpRect.set(ox + 9f * u, oy + 3.5f * u, ox + 15f * u, oy + 13.5f * u);
            c.drawRoundRect(tmpRect, 3f * u, 3f * u, stroke);
            tmpRect.set(ox + 5.8f * u, oy + 7.2f * u, ox + 18.2f * u, oy + 17.4f * u);
            c.drawArc(tmpRect, 12f, 156f, false, stroke);
            c.drawLine(ox + 12f * u, oy + 17.5f * u, ox + 12f * u, oy + 20.8f * u, stroke);
            c.drawLine(ox + 9.2f * u, oy + 20.8f * u, ox + 14.8f * u, oy + 20.8f * u, stroke);
        }

        private void drawStop(Canvas c, float ox, float oy, float u) {
            tmpRect.set(ox + 7f * u, oy + 7f * u, ox + 17f * u, oy + 17f * u);
            c.drawRoundRect(tmpRect, 2.5f * u, 2.5f * u, fill);
        }

        private void drawSend(Canvas c, float ox, float oy, float u) {
            c.drawLine(ox + 12f * u, oy + 18.5f * u, ox + 12f * u, oy + 5.8f * u, stroke);
            tmpPath.reset();
            tmpPath.moveTo(ox + 6.8f * u, oy + 10.8f * u);
            tmpPath.lineTo(ox + 12f * u, oy + 5.5f * u);
            tmpPath.lineTo(ox + 17.2f * u, oy + 10.8f * u);
            c.drawPath(tmpPath, stroke);
        }

        private void drawCamera(Canvas c, float ox, float oy, float u) {
            tmpPath.reset();
            tmpPath.moveTo(ox + 4f * u, oy + 8.5f * u);
            tmpPath.lineTo(ox + 7.2f * u, oy + 8.5f * u);
            tmpPath.lineTo(ox + 8.8f * u, oy + 6f * u);
            tmpPath.lineTo(ox + 15.2f * u, oy + 6f * u);
            tmpPath.lineTo(ox + 16.8f * u, oy + 8.5f * u);
            tmpPath.lineTo(ox + 20f * u, oy + 8.5f * u);
            tmpPath.lineTo(ox + 20f * u, oy + 18.5f * u);
            tmpPath.lineTo(ox + 4f * u, oy + 18.5f * u);
            tmpPath.close();
            c.drawPath(tmpPath, stroke);
            c.drawCircle(ox + 12f * u, oy + 13.5f * u, 3.1f * u, stroke);
        }

        private void drawSpeaker(Canvas c, float ox, float oy, float u, boolean muted) {
            tmpPath.reset();
            tmpPath.moveTo(ox + 4.2f * u, oy + 9.8f * u);
            tmpPath.lineTo(ox + 7.8f * u, oy + 9.8f * u);
            tmpPath.lineTo(ox + 12.2f * u, oy + 6f * u);
            tmpPath.lineTo(ox + 12.2f * u, oy + 18f * u);
            tmpPath.lineTo(ox + 7.8f * u, oy + 14.2f * u);
            tmpPath.lineTo(ox + 4.2f * u, oy + 14.2f * u);
            tmpPath.close();
            c.drawPath(tmpPath, stroke);
            if (muted) {
                c.drawLine(ox + 15.5f * u, oy + 9.5f * u, ox + 20f * u, oy + 14.5f * u, stroke);
                c.drawLine(ox + 20f * u, oy + 9.5f * u, ox + 15.5f * u, oy + 14.5f * u, stroke);
            } else {
                tmpRect.set(ox + 13.5f * u, oy + 9f * u, ox + 17.5f * u, oy + 15f * u);
                c.drawArc(tmpRect, -55f, 110f, false, stroke);
                tmpRect.set(ox + 14.2f * u, oy + 6.4f * u, ox + 20.6f * u, oy + 17.6f * u);
                c.drawArc(tmpRect, -55f, 110f, false, stroke);
            }
        }

        private void drawAutoLoop(Canvas c, float ox, float oy, float u) {
            tmpRect.set(ox + 5.2f * u, oy + 5.2f * u, ox + 18.8f * u, oy + 18.8f * u);
            c.drawArc(tmpRect, -150f, 125f, false, stroke);
            c.drawArc(tmpRect, 30f, 125f, false, stroke);
            tmpPath.reset();
            tmpPath.moveTo(ox + 16.4f * u, oy + 5.4f * u);
            tmpPath.lineTo(ox + 18.6f * u, oy + 8.6f * u);
            tmpPath.lineTo(ox + 15.0f * u, oy + 9.0f * u);
            c.drawPath(tmpPath, stroke);
            tmpPath.reset();
            tmpPath.moveTo(ox + 7.6f * u, oy + 18.6f * u);
            tmpPath.lineTo(ox + 5.4f * u, oy + 15.4f * u);
            tmpPath.lineTo(ox + 9.0f * u, oy + 15.0f * u);
            c.drawPath(tmpPath, stroke);
        }

        private void drawOpenChat(Canvas c, float ox, float oy, float u) {
            tmpPath.reset();
            tmpPath.moveTo(ox + 11.5f * u, oy + 5.5f * u);
            tmpPath.lineTo(ox + 6.5f * u, oy + 5.5f * u);
            tmpPath.lineTo(ox + 6.5f * u, oy + 17.5f * u);
            tmpPath.lineTo(ox + 18.5f * u, oy + 17.5f * u);
            tmpPath.lineTo(ox + 18.5f * u, oy + 12.5f * u);
            c.drawPath(tmpPath, stroke);
            c.drawLine(ox + 12.5f * u, oy + 11.5f * u, ox + 18.8f * u, oy + 5.2f * u, stroke);
            tmpPath.reset();
            tmpPath.moveTo(ox + 14.8f * u, oy + 5.2f * u);
            tmpPath.lineTo(ox + 18.8f * u, oy + 5.2f * u);
            tmpPath.lineTo(ox + 18.8f * u, oy + 9.2f * u);
            c.drawPath(tmpPath, stroke);
        }

        private void drawClose(Canvas c, float ox, float oy, float u) {
            c.drawLine(ox + 7f * u, oy + 7f * u, ox + 17f * u, oy + 17f * u, stroke);
            c.drawLine(ox + 17f * u, oy + 7f * u, ox + 7f * u, oy + 17f * u, stroke);
        }

        @Override
        public void setAlpha(int alpha) {
            stroke.setAlpha(alpha);
            fill.setAlpha(alpha);
            invalidateSelf();
        }

        @Override
        public void setColorFilter(ColorFilter colorFilter) {
            stroke.setColorFilter(colorFilter);
            fill.setColorFilter(colorFilter);
            invalidateSelf();
        }

        @Override
        public int getOpacity() {
            return PixelFormat.TRANSLUCENT;
        }
    }
}
