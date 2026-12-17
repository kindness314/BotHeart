package org.botheart.companion;

import android.animation.ValueAnimator;
import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Shader;
import android.os.SystemClock;
import android.view.View;

/**
 * 「心」流体声波与状态光带视图（对标旗舰系统级语音助手，采用 BotHeart 玫瑰红 × 冰钢青双色谐波）。
 *
 * 严格遵循语义 UI 性能与无障碍红线：
 * - 切后台或浮层隐藏时立刻停止帧循环（零空转）；
 * - 尊重系统减少动态设置（ANIMATOR_DURATION_SCALE == 0 时静默直落终态）。
 */
public final class VoiceAuraView extends View {
    public enum Mode {
        IDLE,
        LISTENING,
        THINKING,
        SPEAKING
    }

    private static final int WAVE_STEPS = 56;

    private final Paint primaryWavePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint secondaryWavePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint fillWavePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint dotPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint idleLinePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint linkPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Path wavePathA = new Path();
    private final Path wavePathB = new Path();
    private final Path fillPath = new Path();
    private final float[] yBCache = new float[WAVE_STEPS + 1];
    private final float density;

    private Mode mode = Mode.IDLE;
    private boolean activeVisible = false;
    private int roseColor = Color.rgb(224, 108, 136);
    private int cyanColor = Color.rgb(90, 196, 212);
    private int idleLineColor = Color.argb(64, 160, 166, 180);

    private float targetRms = 0f;
    private float smoothRms = 0f;
    private float phase = 0f;
    private long lastFrameMs = 0L;
    private boolean loopScheduled = false;

    public VoiceAuraView(Context context) {
        super(context);
        this.density = context.getResources().getDisplayMetrics().density;
        float d = this.density;
        primaryWavePaint.setStyle(Paint.Style.STROKE);
        primaryWavePaint.setStrokeWidth(2.4f * d);
        primaryWavePaint.setStrokeCap(Paint.Cap.ROUND);
        primaryWavePaint.setStrokeJoin(Paint.Join.ROUND);

        secondaryWavePaint.setStyle(Paint.Style.STROKE);
        secondaryWavePaint.setStrokeWidth(1.6f * d);
        secondaryWavePaint.setStrokeCap(Paint.Cap.ROUND);
        secondaryWavePaint.setStrokeJoin(Paint.Join.ROUND);

        fillWavePaint.setStyle(Paint.Style.FILL);
        dotPaint.setStyle(Paint.Style.FILL);

        idleLinePaint.setStyle(Paint.Style.STROKE);
        idleLinePaint.setStrokeWidth(1.4f * d);
        idleLinePaint.setStrokeCap(Paint.Cap.ROUND);

        linkPaint.setStyle(Paint.Style.STROKE);
        linkPaint.setStrokeWidth(1.2f * d);
    }

    public void setPalette(int rose, int cyan, int idleLine) {
        this.roseColor = rose;
        this.cyanColor = cyan;
        this.idleLineColor = idleLine;
        updateShaders(getWidth());
        invalidate();
    }

    public void setMode(Mode newMode) {
        if (this.mode == newMode) return;
        this.mode = newMode;
        if (newMode != Mode.LISTENING) {
            targetRms = 0f;
        }
        lastFrameMs = SystemClock.uptimeMillis();
        ensureAnimationState();
        invalidate();
    }

    public void setRmsLevel(float level) {
        targetRms = Math.max(0f, Math.min(1f, level));
        if (activeVisible && mode == Mode.LISTENING && !loopScheduled) {
            ensureAnimationState();
        }
    }

    public void setActiveVisible(boolean visible) {
        this.activeVisible = visible;
        if (!visible) {
            loopScheduled = false;
            smoothRms = 0f;
            targetRms = 0f;
        } else {
            lastFrameMs = SystemClock.uptimeMillis();
            ensureAnimationState();
        }
        invalidate();
    }

    private boolean isReducedMotion() {
        return !ValueAnimator.areAnimatorsEnabled();
    }

    private void ensureAnimationState() {
        if (!activeVisible || !isAttachedToWindow() || isReducedMotion() || mode == Mode.IDLE) {
            loopScheduled = false;
            return;
        }
        if (!loopScheduled) {
            loopScheduled = true;
            postInvalidateOnAnimation();
        }
    }

    @Override
    protected void onAttachedToWindow() {
        super.onAttachedToWindow();
        ensureAnimationState();
    }

    @Override
    protected void onDetachedFromWindow() {
        loopScheduled = false;
        super.onDetachedFromWindow();
    }

    @Override
    protected void onSizeChanged(int w, int h, int oldw, int oldh) {
        super.onSizeChanged(w, h, oldw, oldh);
        updateShaders(w);
    }

    private void updateShaders(int w) {
        if (w <= 0) return;
        primaryWavePaint.setShader(new LinearGradient(
                0f, 0f, w, 0f,
                new int[]{withAlpha(cyanColor, 0), cyanColor, roseColor, withAlpha(roseColor, 0)},
                new float[]{0f, 0.24f, 0.76f, 1f},
                Shader.TileMode.CLAMP
        ));
        secondaryWavePaint.setShader(new LinearGradient(
                0f, 0f, w, 0f,
                new int[]{withAlpha(roseColor, 0), withAlpha(roseColor, 170), withAlpha(cyanColor, 185), withAlpha(cyanColor, 0)},
                new float[]{0f, 0.28f, 0.72f, 1f},
                Shader.TileMode.CLAMP
        ));
        fillWavePaint.setShader(new LinearGradient(
                0f, 0f, w, 0f,
                new int[]{withAlpha(cyanColor, 0), withAlpha(cyanColor, 34), withAlpha(roseColor, 42), withAlpha(roseColor, 0)},
                new float[]{0f, 0.30f, 0.70f, 1f},
                Shader.TileMode.CLAMP
        ));
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int w = getWidth();
        int h = getHeight();
        if (w <= 0 || h <= 0) return;

        long now = SystemClock.uptimeMillis();
        float dt = lastFrameMs == 0L ? 0.016f : Math.min(0.05f, Math.max(0.004f, (now - lastFrameMs) / 1000f));
        lastFrameMs = now;

        boolean reduced = isReducedMotion();
        float cy = h * 0.5f;

        if (mode == Mode.IDLE) {
            loopScheduled = false;
            idleLinePaint.setColor(idleLineColor);
            canvas.drawLine(w * 0.14f, cy, w * 0.86f, cy, idleLinePaint);
            // 居中克制的红蓝双点（BotHeart 叙事印记）
            float d = density;
            dotPaint.setColor(withAlpha(roseColor, 180));
            canvas.drawCircle(w * 0.5f - 6f * d, cy, 2.3f * d, dotPaint);
            dotPaint.setColor(withAlpha(cyanColor, 180));
            canvas.drawCircle(w * 0.5f + 6f * d, cy, 2.3f * d, dotPaint);
            return;
        }

        if (mode == Mode.THINKING) {
            if (!reduced) {
                phase += dt * 3.2f;
            }
            drawThinkingOrbital(canvas, w, h, cy, reduced);
            scheduleNextIfNeeded();
            return;
        }

        // LISTENING 或 SPEAKING：平滑插值 RMS 并绘制三层流体谐波
        float targetAmp;
        if (mode == Mode.LISTENING) {
            if (!reduced) {
                phase += dt * (4.4f + smoothRms * 5.2f);
            }
            float breath = 0.24f + 0.08f * (float) Math.sin(phase * 0.65f);
            float desired = Math.max(breath, Math.min(1f, targetRms * 1.45f + 0.16f));
            smoothRms += (desired - smoothRms) * Math.min(1f, dt * 14f);
            targetAmp = reduced ? 0.38f : smoothRms;
        } else {
            // SPEAKING：柔和语调起伏
            if (!reduced) {
                phase += dt * 5.4f;
            }
            float cadence = 0.36f + 0.24f * (float) Math.sin(phase * 0.85f) * (float) Math.cos(phase * 0.37f);
            smoothRms += (cadence - smoothRms) * Math.min(1f, dt * 10f);
            targetAmp = reduced ? 0.32f : Math.max(0.18f, smoothRms);
        }

        drawHarmonicWaves(canvas, w, h, cy, targetAmp);
        scheduleNextIfNeeded();
    }

    private void drawThinkingOrbital(Canvas canvas, int w, int h, float cy, boolean reduced) {
        float d = density;
        float span = Math.min(w * 0.24f, 68f * d);
        float offset = reduced ? span * 0.35f : (float) Math.sin(phase) * span * 0.48f;
        float pulse = reduced ? 1f : (0.85f + 0.25f * (float) Math.cos(phase * 1.4f));

        // 细连接丝
        linkPaint.setColor(withAlpha(roseColor, 85));
        canvas.drawLine(w * 0.5f - offset, cy, w * 0.5f + offset, cy, linkPaint);

        // 玫瑰红与冰钢青双核呼吸
        dotPaint.setColor(withAlpha(roseColor, 48));
        canvas.drawCircle(w * 0.5f - offset, cy, 10f * d * pulse, dotPaint);
        dotPaint.setColor(roseColor);
        canvas.drawCircle(w * 0.5f - offset, cy, 4.2f * d, dotPaint);

        dotPaint.setColor(withAlpha(cyanColor, 48));
        canvas.drawCircle(w * 0.5f + offset, cy, 10f * d * (1.85f - pulse), dotPaint);
        dotPaint.setColor(cyanColor);
        canvas.drawCircle(w * 0.5f + offset, cy, 4.2f * d, dotPaint);
    }

    private void drawHarmonicWaves(Canvas canvas, int w, int h, float cy, float amp) {
        float maxH = h * 0.42f * amp;
        int steps = WAVE_STEPS;
        wavePathA.reset();
        wavePathB.reset();
        fillPath.reset();

        for (int i = 0; i <= steps; i++) {
            float t = (float) i / steps;
            float x = t * w;
            // 汉宁窗包络，两端平滑归零
            float env = (float) Math.pow(Math.sin(Math.PI * t), 1.65);
            float yA = cy + (float) (
                    Math.sin(t * Math.PI * 3.4 - phase) * 0.68
                            + Math.sin(t * Math.PI * 6.2 + phase * 1.35) * 0.32
            ) * maxH * env;
            float yB = cy + (float) (
                    Math.sin(t * Math.PI * 2.8 + phase * 0.92 + 1.1) * 0.72
                            + Math.cos(t * Math.PI * 5.1 - phase * 1.15) * 0.28
            ) * (maxH * 0.78f) * env;
            yBCache[i] = yB;

            if (i == 0) {
                wavePathA.moveTo(x, yA);
                wavePathB.moveTo(x, yB);
                fillPath.moveTo(x, yA);
            } else {
                wavePathA.lineTo(x, yA);
                wavePathB.lineTo(x, yB);
                fillPath.lineTo(x, yA);
            }
        }
        // 反向闭合填充光晕带（直接复用缓存的 yB，消除重复三角函数计算）
        for (int i = steps; i >= 0; i--) {
            float x = ((float) i / steps) * w;
            fillPath.lineTo(x, yBCache[i]);
        }
        fillPath.close();

        canvas.drawPath(fillPath, fillWavePaint);
        canvas.drawPath(wavePathB, secondaryWavePaint);
        canvas.drawPath(wavePathA, primaryWavePaint);
    }

    private void scheduleNextIfNeeded() {
        if (activeVisible && isAttachedToWindow() && !isReducedMotion() && mode != Mode.IDLE) {
            loopScheduled = true;
            postInvalidateOnAnimation();
        } else {
            loopScheduled = false;
        }
    }

    private static int withAlpha(int color, int alpha) {
        return Color.argb(Math.max(0, Math.min(255, alpha)), Color.red(color), Color.green(color), Color.blue(color));
    }
}
