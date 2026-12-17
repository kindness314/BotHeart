package org.botheart.companion;

import android.animation.ValueAnimator;
import android.content.Context;
import android.content.Intent;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Outline;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.Looper;
import android.text.Editable;
import android.text.TextUtils;
import android.text.TextWatcher;
import android.util.Base64;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.ViewOutlineProvider;
import android.view.WindowInsets;
import android.view.animation.PathInterpolator;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.HorizontalScrollView;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * 「心」旗舰级语音与识屏悬浮卡片视图（v0.10.0）。
 *
 * 设计契约（对齐 BOTHEART_UI.md + semantic-ui）：
 * 1. 明暗双极性：自动跟随系统浅色（暖米白 #FCFAF7）与深色（工业暗灰 #161920）主题。
 * 2. 悬浮圆角岛 + 底部氛围光晕 + BotHeart 玫瑰红 × 冰钢青流体声波（VoiceAuraView）。
 * 3. 单行清爽顶栏：头像状态环 + 单行标题状态 + 4 枚统一描边矢量图标键（零文字挤爆/折行）。
 * 4. 统一底部胶囊输入坞：左拍图图标 + 宽敞输入框 + 右侧智能形态主球（空=说话 / 有字=发送 / 收音或思考=停止）。
 * 5. 支持顶部下拉手势优雅收起、最大高度受限的可滚回复区、以及全链路无障碍与减少动态适配。
 */
public final class AssistantOverlayView extends FrameLayout {
    public interface HostCallbacks {
        void onDismissRequested();
        default void onRequestOpenChat() {}
        default void onRequestCameraSnap() {}
    }

    private static final class Palette {
        final boolean dark;
        final int scrim;
        final int sheetBg;
        final int sheetBorder;
        final int dockBg;
        final int dockBorder;
        final int chipBg;
        final int chipBorder;
        final int accent;
        final int accentActive;
        final int accentSoft;
        final int cyan;
        final int cyanSoft;
        final int okText;
        final int okBg;
        final int warnBg;
        final int warnBorder;
        final int warnTitle;
        final int textPrimary;
        final int textSecondary;
        final int textMuted;
        final int handleColor;
        final int idleLine;
        final int iconBtnBg;

        Palette(boolean dark) {
            this.dark = dark;
            if (dark) {
                scrim = Color.argb(136, 6, 8, 12);
                sheetBg = Color.argb(246, 22, 25, 32);
                sheetBorder = Color.argb(34, 255, 255, 255);
                dockBg = Color.rgb(33, 37, 48);
                dockBorder = Color.argb(30, 255, 255, 255);
                chipBg = Color.rgb(34, 39, 50);
                chipBorder = Color.argb(28, 255, 255, 255);
                accent = Color.rgb(224, 108, 136);
                accentActive = Color.rgb(214, 62, 96);
                accentSoft = Color.argb(46, 224, 108, 136);
                cyan = Color.rgb(90, 196, 212);
                cyanSoft = Color.argb(40, 90, 196, 212);
                okText = Color.rgb(92, 214, 158);
                okBg = Color.argb(38, 74, 201, 140);
                warnBg = Color.rgb(48, 28, 34);
                warnBorder = Color.rgb(224, 108, 136);
                warnTitle = Color.rgb(255, 168, 186);
                textPrimary = Color.rgb(242, 240, 236);
                textSecondary = Color.rgb(214, 211, 218);
                textMuted = Color.rgb(162, 159, 170);
                handleColor = Color.argb(72, 255, 255, 255);
                idleLine = Color.argb(56, 162, 159, 170);
                iconBtnBg = Color.argb(22, 255, 255, 255);
            } else {
                scrim = Color.argb(92, 24, 20, 24);
                sheetBg = Color.argb(248, 252, 250, 247);
                sheetBorder = Color.argb(36, 165, 49, 79);
                dockBg = Color.rgb(243, 236, 232);
                dockBorder = Color.rgb(230, 219, 214);
                chipBg = Color.rgb(246, 240, 237);
                chipBorder = Color.rgb(232, 222, 218);
                accent = Color.rgb(165, 49, 79);
                accentActive = Color.rgb(198, 42, 78);
                accentSoft = Color.argb(34, 165, 49, 79);
                cyan = Color.rgb(31, 110, 122);
                cyanSoft = Color.argb(30, 31, 110, 122);
                okText = Color.rgb(25, 122, 79);
                okBg = Color.rgb(230, 245, 238);
                warnBg = Color.rgb(251, 231, 233);
                warnBorder = Color.rgb(166, 44, 62);
                warnTitle = Color.rgb(129, 28, 49);
                textPrimary = Color.rgb(31, 28, 36);
                textSecondary = Color.rgb(66, 60, 72);
                textMuted = Color.rgb(104, 96, 108);
                handleColor = Color.argb(68, 96, 86, 94);
                idleLine = Color.argb(60, 130, 118, 126);
                iconBtnBg = Color.rgb(242, 235, 231);
            }
        }
    }

    private final Context appContext;
    private final HostCallbacks host;
    private final Palette palette;
    private final float density;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService netExecutor = Executors.newSingleThreadExecutor();
    private final AssistantVoiceController voice;
    private final AtomicReference<AtomicBoolean> activeCancel = new AtomicReference<>(null);
    private final AtomicReference<HttpsURLConnection> activeConn = new AtomicReference<>(null);

    private final View ambientGlowView;
    private final LinearLayout sheet;
    private final FrameLayout avatarRing;
    private final TextView statusView;
    private final ImageView autoContinueBtn;
    private final ImageView muteBtn;
    private final TextView screenChip;
    private final TextView photoChip;
    private final HorizontalScrollView quickChipsScroll;
    private final TextView userTranscriptView;
    private final TextView actionBadgeView;
    private final LinearLayout confirmCard;
    private final TextView confirmSummaryView;
    private final TextView replyView;
    private final MaxHeightScrollView replyScroll;
    private final VoiceAuraView voiceAuraView;
    private final EditText inputField;
    private final ImageView primaryOrbBtn;

    private ChatConnection connection;
    private ScreenContextExtractor.ExtractedScreen capturedScreen;
    private byte[] capturedScreenshotJpeg;
    private byte[] capturedPhotoJpeg;
    private boolean includeScreen = false;
    private boolean autoContinue;
    private boolean sessionVisible = false;
    private boolean busy = false;
    private boolean hasUserInteracted = false;
    private String pendingConfirmRequestId;
    private JSONObject pendingConfirmAction;
    private float dragStartY = 0f;
    private boolean draggingSheet = false;

    public AssistantOverlayView(Context context, HostCallbacks host) {
        super(context);
        this.appContext = context.getApplicationContext();
        this.host = host;
        this.density = context.getResources().getDisplayMetrics().density;
        boolean night = (context.getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)
                == Configuration.UI_MODE_NIGHT_YES;
        this.palette = new Palette(night);

        setBackgroundColor(palette.scrim);
        setClickable(true);
        setFocusable(true);
        setClipChildren(false);
        setOnClickListener(v -> dismissOverlay());

        // 底部全宽氛围光晕（仅在聆听/思考/播报时柔和亮起，模拟旗舰系统级语音助手底光）
        ambientGlowView = new View(context);
        var glowBg = new GradientDrawable(
                GradientDrawable.Orientation.BOTTOM_TOP,
                new int[]{
                        withAlpha(palette.accent, palette.dark ? 115 : 88),
                        withAlpha(palette.cyan, palette.dark ? 44 : 32),
                        Color.TRANSPARENT
                }
        );
        ambientGlowView.setBackground(glowBg);
        ambientGlowView.setAlpha(0f);
        var glowLp = new LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(156));
        glowLp.gravity = Gravity.BOTTOM;
        addView(ambientGlowView, glowLp);

        // 悬浮圆角岛主卡片
        sheet = new LinearLayout(context);
        sheet.setOrientation(LinearLayout.VERTICAL);
        sheet.setBackground(roundRect(palette.sheetBg, dp(28), dp(28), dp(28), dp(28), palette.sheetBorder));
        sheet.setPadding(dp(18), dp(10), dp(18), dp(16));
        sheet.setElevation(dp(18));
        sheet.setClickable(true);
        sheet.setClipToOutline(true);

        var sheetParams = new LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        sheetParams.gravity = Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL;
        sheetParams.leftMargin = dp(10);
        sheetParams.rightMargin = dp(10);
        sheetParams.bottomMargin = dp(12);
        addView(sheet, sheetParams);

        setOnApplyWindowInsetsListener((v, insets) -> {
            int navBottom = insets.getInsets(WindowInsets.Type.navigationBars()).bottom;
            int imeBottom = insets.getInsets(WindowInsets.Type.ime()).bottom;
            var lp = (LayoutParams) sheet.getLayoutParams();
            lp.bottomMargin = Math.max(navBottom, imeBottom) + dp(10);
            sheet.setLayoutParams(lp);
            return insets;
        });

        // 顶部拖拽区（支持下拉收起）
        var dragZone = new FrameLayout(context);
        dragZone.setPadding(0, dp(2), 0, dp(10));
        var handle = new View(context);
        handle.setBackground(roundRect(palette.handleColor, dp(3), dp(3), dp(3), dp(3), 0));
        var handleLp = new FrameLayout.LayoutParams(dp(38), dp(4));
        handleLp.gravity = Gravity.CENTER_HORIZONTAL;
        dragZone.addView(handle, handleLp);
        attachSwipeToDismiss(dragZone);
        sheet.addView(dragZone, lpMatchWrap(0, 0, 0, 0));

        // 单行顶栏：头像光环 + 名字/状态 + 4 枚统一矢量图标键
        var header = new LinearLayout(context);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        header.setMinimumHeight(dp(44));
        attachSwipeToDismiss(header);
        sheet.addView(header, lpMatchWrap(0, 0, 0, dp(10)));

        avatarRing = new FrameLayout(context);
        avatarRing.setBackground(circleDrawable(palette.iconBtnBg, palette.sheetBorder));
        avatarRing.setPadding(dp(2), dp(2), dp(2), dp(2));
        var avatarImg = new ImageView(context);
        avatarImg.setImageResource(R.drawable.chat_avatar);
        avatarImg.setScaleType(ImageView.ScaleType.CENTER_CROP);
        avatarImg.setClipToOutline(true);
        avatarImg.setOutlineProvider(new ViewOutlineProvider() {
            @Override
            public void getOutline(View view, Outline outline) {
                outline.setOval(0, 0, view.getWidth(), view.getHeight());
            }
        });
        avatarRing.addView(avatarImg, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        header.addView(avatarRing, lpFixed(dp(38), dp(38), 0, 0, dp(10), 0));

        var titleCol = new LinearLayout(context);
        titleCol.setOrientation(LinearLayout.VERTICAL);
        var titleColLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        header.addView(titleCol, titleColLp);

        var titleView = new TextView(context);
        titleView.setText("心");
        titleView.setTextColor(palette.textPrimary);
        titleView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16.5f);
        titleView.setTypeface(Typeface.DEFAULT_BOLD);
        titleView.setSingleLine(true);
        titleCol.addView(titleView);

        statusView = new TextView(context);
        statusView.setText("随时听你说");
        statusView.setTextColor(palette.textMuted);
        statusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        statusView.setSingleLine(true);
        statusView.setEllipsize(TextUtils.TruncateAt.END);
        titleCol.addView(statusView);

        autoContinue = AssistantStatusHelper.isAutoContinueEnabled(appContext);
        autoContinueBtn = makeHeaderIconButton(context, AssistantIcons.Kind.AUTO_LOOP, "连续对话开关");
        autoContinueBtn.setOnClickListener(v -> toggleAutoContinue());
        header.addView(autoContinueBtn, lpFixed(dp(38), dp(38), dp(6), 0, 0, 0));

        muteBtn = makeHeaderIconButton(context, AssistantIcons.Kind.SPEAKER_ON, "语音播报开关");
        muteBtn.setOnClickListener(v -> toggleMute());
        header.addView(muteBtn, lpFixed(dp(38), dp(38), dp(6), 0, 0, 0));

        var openAppBtn = makeHeaderIconButton(context, AssistantIcons.Kind.OPEN_CHAT, "进入完整对话");
        openAppBtn.setOnClickListener(v -> openFullChat());
        header.addView(openAppBtn, lpFixed(dp(38), dp(38), dp(6), 0, 0, 0));

        var closeBtn = makeHeaderIconButton(context, AssistantIcons.Kind.CLOSE, "收起语音助理");
        closeBtn.setOnClickListener(v -> dismissOverlay());
        header.addView(closeBtn, lpFixed(dp(38), dp(38), dp(6), 0, 0, 0));

        // 屏幕上下文胶囊（捕获到前台屏幕内容时出现，默认隐私关闭）
        screenChip = new TextView(context);
        screenChip.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        screenChip.setPadding(dp(12), dp(7), dp(12), dp(7));
        screenChip.setSingleLine(true);
        screenChip.setEllipsize(TextUtils.TruncateAt.END);
        screenChip.setVisibility(GONE);
        screenChip.setOnClickListener(v -> {
            includeScreen = !includeScreen;
            refreshScreenChip();
        });
        sheet.addView(screenChip, lpWrap(0, 0, 0, dp(8)));

        // 实拍照片胶囊
        photoChip = new TextView(context);
        photoChip.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        photoChip.setPadding(dp(12), dp(7), dp(12), dp(7));
        photoChip.setTextColor(palette.accent);
        photoChip.setBackground(roundRect(palette.accentSoft, dp(14), dp(14), dp(14), dp(14), palette.accent));
        photoChip.setVisibility(GONE);
        photoChip.setOnClickListener(v -> {
            capturedPhotoJpeg = null;
            photoChip.setVisibility(GONE);
        });
        sheet.addView(photoChip, lpWrap(0, 0, 0, dp(8)));

        // 用户实时转写 / 刚说出口的话
        userTranscriptView = new TextView(context);
        userTranscriptView.setTextColor(palette.textSecondary);
        userTranscriptView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        userTranscriptView.setPadding(dp(14), dp(9), dp(14), dp(9));
        userTranscriptView.setBackground(roundRect(palette.chipBg, dp(16), dp(16), dp(16), dp(16), palette.chipBorder));
        userTranscriptView.setMaxLines(3);
        userTranscriptView.setEllipsize(TextUtils.TruncateAt.END);
        userTranscriptView.setVisibility(GONE);
        sheet.addView(userTranscriptView, lpMatchWrap(0, 0, 0, dp(8)));

        // 动作执行回执徽章
        actionBadgeView = new TextView(context);
        actionBadgeView.setTextColor(palette.okText);
        actionBadgeView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        actionBadgeView.setTypeface(Typeface.DEFAULT_BOLD);
        actionBadgeView.setPadding(dp(12), dp(7), dp(12), dp(7));
        actionBadgeView.setBackground(roundRect(palette.okBg, dp(12), dp(12), dp(12), dp(12), 0));
        actionBadgeView.setVisibility(GONE);
        sheet.addView(actionBadgeView, lpWrap(0, 0, 0, dp(8)));

        // 高风险动作二次确认卡
        confirmCard = new LinearLayout(context);
        confirmCard.setOrientation(LinearLayout.VERTICAL);
        confirmCard.setBackground(roundRect(palette.warnBg, dp(18), dp(18), dp(18), dp(18), palette.warnBorder));
        confirmCard.setPadding(dp(14), dp(12), dp(14), dp(12));
        confirmCard.setVisibility(GONE);
        sheet.addView(confirmCard, lpMatchWrap(0, 0, 0, dp(10)));

        var confirmTitle = new TextView(context);
        confirmTitle.setText("需要你的确认");
        confirmTitle.setTextColor(palette.warnTitle);
        confirmTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        confirmTitle.setTypeface(Typeface.DEFAULT_BOLD);
        confirmCard.addView(confirmTitle);

        confirmSummaryView = new TextView(context);
        confirmSummaryView.setTextColor(palette.textPrimary);
        confirmSummaryView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f);
        confirmCard.addView(confirmSummaryView, lpMatchWrap(0, dp(4), 0, dp(12)));

        var confirmBtns = new LinearLayout(context);
        confirmBtns.setOrientation(LinearLayout.HORIZONTAL);
        confirmCard.addView(confirmBtns, lpMatchWrap(0, 0, 0, 0));

        var confirmOkBtn = makePillButton(context, "确认执行", palette.accent, Color.WHITE);
        confirmOkBtn.setGravity(Gravity.CENTER);
        confirmOkBtn.setTypeface(Typeface.DEFAULT_BOLD);
        confirmOkBtn.setOnClickListener(v -> resolveConfirm(true));
        confirmBtns.addView(confirmOkBtn, new LinearLayout.LayoutParams(0, dp(44), 1f));

        var confirmCancelBtn = makePillButton(context, "取消", palette.dockBg, palette.textSecondary);
        confirmCancelBtn.setGravity(Gravity.CENTER);
        confirmCancelBtn.setOnClickListener(v -> resolveConfirm(false));
        var cancelLp = new LinearLayout.LayoutParams(0, dp(44), 1f);
        cancelLp.leftMargin = dp(8);
        confirmBtns.addView(confirmCancelBtn, cancelLp);

        // 「心」回复展示区（受最大高度保护的可滚动容器，绝不把顶栏顶出屏幕）
        replyScroll = new MaxHeightScrollView(context, dp(220));
        replyScroll.setVerticalScrollBarEnabled(false);
        replyScroll.setOverScrollMode(OVER_SCROLL_IF_CONTENT_SCROLLS);
        sheet.addView(replyScroll, lpMatchWrap(0, 0, 0, dp(8)));

        replyView = new TextView(context);
        replyView.setText("我在呢，直接说就好。");
        replyView.setTextColor(palette.textPrimary);
        replyView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        replyView.setLineSpacing(dp(4), 1.12f);
        replyView.setPadding(dp(2), dp(4), dp(2), dp(4));
        replyScroll.addView(replyView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // 首次唤起时的轻量快捷建议芯片（一旦开始对话自动隐藏，保持界面克制干净）
        quickChipsScroll = new HorizontalScrollView(context);
        quickChipsScroll.setHorizontalScrollBarEnabled(false);
        quickChipsScroll.setHorizontalFadingEdgeEnabled(true);
        quickChipsScroll.setFadingEdgeLength(dp(20));
        quickChipsScroll.setOverScrollMode(OVER_SCROLL_NEVER);
        var chipsRow = new LinearLayout(context);
        chipsRow.setOrientation(LinearLayout.HORIZONTAL);
        String[][] suggestions = new String[][]{
                {"查电量", "看看电量"},
                {"手电筒", "打开手电筒"},
                {"读通知", "读一下通知"},
                {"下一首", "下一首歌"}
        };
        for (int i = 0; i < suggestions.length; i++) {
            final String label = suggestions[i][0];
            final String query = suggestions[i][1];
            var chip = new TextView(context);
            chip.setText(label);
            chip.setTextColor(palette.textSecondary);
            chip.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
            chip.setPadding(dp(13), dp(7), dp(13), dp(7));
            chip.setBackground(roundRect(palette.chipBg, dp(16), dp(16), dp(16), dp(16), palette.chipBorder));
            chip.setOnClickListener(v -> {
                userTranscriptView.setVisibility(VISIBLE);
                userTranscriptView.setText(query);
                sendQuery(query);
            });
            chipsRow.addView(chip, lpWrap(i == 0 ? 0 : dp(8), 0, 0, 0));
        }
        quickChipsScroll.addView(chipsRow, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        sheet.addView(quickChipsScroll, lpMatchWrap(0, 0, 0, dp(8)));

        // 流体双色声波状态舞台（点击可直接启停/打断语音）
        voiceAuraView = new VoiceAuraView(context);
        voiceAuraView.setPalette(palette.accent, palette.cyan, palette.idleLine);
        voiceAuraView.setContentDescription("语音状态波形，点按可切换说话或停止");
        voiceAuraView.setOnClickListener(v -> handlePrimaryOrbTap());
        sheet.addView(voiceAuraView, lpFixed(ViewGroup.LayoutParams.MATCH_PARENT, dp(36), 0, 0, 0, dp(10)));

        // 统一底部胶囊输入坞（左拍图 + 宽敞输入框 + 右侧智能主动作球）
        var dock = new LinearLayout(context);
        dock.setOrientation(LinearLayout.HORIZONTAL);
        dock.setGravity(Gravity.CENTER_VERTICAL);
        dock.setBackground(roundRect(palette.dockBg, dp(26), dp(26), dp(26), dp(26), palette.dockBorder));
        dock.setPadding(dp(6), dp(4), dp(6), dp(4));
        dock.setMinimumHeight(dp(52));
        sheet.addView(dock, lpMatchWrap(0, 0, 0, 0));

        var snapBtn = new ImageView(context);
        snapBtn.setScaleType(ImageView.ScaleType.CENTER_INSIDE);
        snapBtn.setPadding(dp(10), dp(10), dp(10), dp(10));
        snapBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.CAMERA, palette.textSecondary, density));
        snapBtn.setContentDescription("拍图问心");
        snapBtn.setOnClickListener(v -> triggerCameraSnap());
        dock.addView(snapBtn, lpFixed(dp(44), dp(44), 0, 0, dp(2), 0));

        inputField = new EditText(context);
        inputField.setHint("问点什么，或直接说…");
        inputField.setHintTextColor(palette.textMuted);
        inputField.setTextColor(palette.textPrimary);
        inputField.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        inputField.setSingleLine(true);
        inputField.setImeOptions(EditorInfo.IME_ACTION_SEND);
        inputField.setBackground(null);
        inputField.setPadding(dp(4), dp(8), dp(8), dp(8));
        inputField.setMinHeight(dp(44));
        inputField.setOnEditorActionListener((tv, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_SEND) {
                submitInputField();
                return true;
            }
            return false;
        });
        inputField.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) {}
            @Override public void afterTextChanged(Editable s) {
                refreshPrimaryOrb();
            }
        });
        var inputLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        dock.addView(inputField, inputLp);

        primaryOrbBtn = new ImageView(context);
        primaryOrbBtn.setScaleType(ImageView.ScaleType.CENTER_INSIDE);
        primaryOrbBtn.setPadding(dp(10), dp(10), dp(10), dp(10));
        primaryOrbBtn.setContentDescription("语音输入");
        primaryOrbBtn.setOnClickListener(v -> handlePrimaryOrbTap());
        dock.addView(primaryOrbBtn, lpFixed(dp(44), dp(44), dp(4), 0, 0, 0));

        voice = new AssistantVoiceController(appContext, new AssistantVoiceController.Listener() {
            @Override
            public void onListeningStateChanged(boolean listening, String statusHint) {
                if (listening) {
                    setVisualState(VoiceAuraView.Mode.LISTENING,
                            statusHint.isEmpty() ? "正在聆听…" : statusHint);
                } else {
                    voiceAuraView.setRmsLevel(0f);
                    if (!busy) {
                        setVisualState(VoiceAuraView.Mode.IDLE,
                                statusHint.isEmpty() ? "随时听你说" : statusHint);
                    }
                }
                refreshPrimaryOrb();
            }

            @Override
            public void onRmsLevel(float level) {
                voiceAuraView.setRmsLevel(level);
                if (sessionVisible && voice.isListening()) {
                    ambientGlowView.setAlpha(0.45f + Math.min(0.55f, level * 0.65f));
                }
            }

            @Override
            public void onPartialTranscript(String text) {
                hideQuickChipsOnceUsed();
                userTranscriptView.setVisibility(VISIBLE);
                userTranscriptView.setText("“" + text + "”");
            }

            @Override
            public void onFinalTranscript(String text) {
                hideQuickChipsOnceUsed();
                userTranscriptView.setVisibility(VISIBLE);
                userTranscriptView.setText(text);
                sendQuery(text);
            }

            @Override
            public void onRecognitionError(String message) {
                statusView.setText(message);
                setVisualState(VoiceAuraView.Mode.IDLE, message);
                refreshPrimaryOrb();
            }

            @Override
            public void onSpeakingChanged(boolean speaking) {
                if (speaking && !busy) {
                    setVisualState(VoiceAuraView.Mode.SPEAKING, "回复中 · 点此可打断");
                } else if (!busy && !voice.isListening()) {
                    setVisualState(VoiceAuraView.Mode.IDLE, "随时听你说");
                }
                refreshPrimaryOrb();
            }

            @Override
            public void onPlaybackAllDone() {
                if (sessionVisible && autoContinue && !busy && !voice.isListening()
                        && pendingConfirmRequestId == null) {
                    main.postDelayed(() -> {
                        if (sessionVisible && autoContinue && !busy && !voice.isListening()
                                && pendingConfirmRequestId == null) {
                            voice.startListening();
                        }
                    }, 360L);
                }
            }
        });

        refreshAutoContinueButton();
        refreshMuteButton();
        refreshPrimaryOrb();
    }

    public void onSessionShown(boolean autoListen) {
        sessionVisible = true;
        voiceAuraView.setActiveVisible(true);
        WakeWordService.setMicYielded(true);
        animateSheetEntrance();
        loadConnectionAsync();
        if (autoListen && !busy && AssistantStatusHelper.isAutoListenEnabled(appContext)) {
            main.postDelayed(() -> {
                if (sessionVisible && !busy && !voice.isListening()) {
                    voice.startListening();
                }
            }, 90L);
        }
    }

    public void setCapturedScreen(ScreenContextExtractor.ExtractedScreen screen) {
        main.post(() -> {
            this.capturedScreen = screen;
            refreshScreenChip();
        });
    }

    public void setCapturedScreenshot(Bitmap bitmap) {
        if (bitmap == null) return;
        netExecutor.execute(() -> {
            byte[] jpeg = ScreenContextExtractor.compressScreenshot(bitmap);
            if (jpeg != null && jpeg.length > 0) {
                main.post(() -> {
                    this.capturedScreenshotJpeg = jpeg;
                    refreshScreenChip();
                });
            }
        });
    }

    public void setCapturedPhoto(byte[] jpegBytes) {
        main.post(() -> {
            this.capturedPhotoJpeg = jpegBytes;
            if (jpegBytes != null && jpegBytes.length > 0) {
                hideQuickChipsOnceUsed();
                photoChip.setText("已附带实拍照片（" + Math.max(1, jpegBytes.length / 1024) + " KB）· 点此移除");
                photoChip.setVisibility(VISIBLE);
                statusView.setText("照片已就绪，直接说话问我吧");
                if (sessionVisible && !busy && !voice.isListening()) {
                    voice.startListening();
                }
            } else {
                photoChip.setVisibility(GONE);
            }
        });
    }

    public void onSessionHidden() {
        sessionVisible = false;
        voiceAuraView.setActiveVisible(false);
        ambientGlowView.animate().cancel();
        ambientGlowView.setAlpha(0f);
        cancelActiveRequest();
        voice.stopListening();
        voice.stopSpeaking();
        resolveConfirm(false);
        capturedScreen = null;
        capturedScreenshotJpeg = null;
        capturedPhotoJpeg = null;
        photoChip.setVisibility(GONE);
        includeScreen = false;
        refreshScreenChip();
        WakeWordService.setMicYielded(false);
    }

    public void destroy() {
        onSessionHidden();
        voice.destroy();
        netExecutor.shutdownNow();
    }

    private void animateSheetEntrance() {
        sheet.animate().cancel();
        if (!ValueAnimator.areAnimatorsEnabled()) {
            sheet.setTranslationY(0f);
            sheet.setAlpha(1f);
            return;
        }
        sheet.setTranslationY(dp(34));
        sheet.setAlpha(0f);
        sheet.animate()
                .translationY(0f)
                .alpha(1f)
                .setDuration(230L)
                .setInterpolator(new PathInterpolator(0.16f, 1f, 0.3f, 1f))
                .start();
    }

    private void attachSwipeToDismiss(View target) {
        target.setOnTouchListener((v, ev) -> {
            switch (ev.getActionMasked()) {
                case MotionEvent.ACTION_DOWN -> {
                    dragStartY = ev.getRawY();
                    draggingSheet = false;
                    return true;
                }
                case MotionEvent.ACTION_MOVE -> {
                    float dy = ev.getRawY() - dragStartY;
                    if (dy > dp(6)) {
                        draggingSheet = true;
                        sheet.setTranslationY(dy);
                        float fade = Math.max(0.35f, 1f - dy / dp(260));
                        sheet.setAlpha(fade);
                    }
                    return true;
                }
                case MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    if (draggingSheet) {
                        float dy = ev.getRawY() - dragStartY;
                        draggingSheet = false;
                        if (dy > dp(78)) {
                            dismissOverlay();
                        } else {
                            sheet.animate().translationY(0f).alpha(1f).setDuration(180L).start();
                        }
                        return true;
                    }
                    return false;
                }
                default -> {
                    return false;
                }
            }
        });
    }

    private void setVisualState(VoiceAuraView.Mode mode, String statusText) {
        if (statusText != null && !statusText.isEmpty()) {
            statusView.setText(statusText);
        }
        voiceAuraView.setMode(mode);
        switch (mode) {
            case LISTENING -> {
                avatarRing.setBackground(circleDrawable(palette.accentSoft, palette.accent));
                animateGlow(0.72f);
            }
            case THINKING -> {
                avatarRing.setBackground(circleDrawable(palette.cyanSoft, palette.cyan));
                animateGlow(0.48f);
            }
            case SPEAKING -> {
                avatarRing.setBackground(circleDrawable(palette.accentSoft, palette.accent));
                animateGlow(0.55f);
            }
            case IDLE -> {
                avatarRing.setBackground(circleDrawable(palette.iconBtnBg, palette.sheetBorder));
                animateGlow(0f);
            }
        }
    }

    private void animateGlow(float targetAlpha) {
        if (!ValueAnimator.areAnimatorsEnabled()) {
            ambientGlowView.setAlpha(targetAlpha);
            return;
        }
        ambientGlowView.animate().alpha(targetAlpha).setDuration(220L).start();
    }

    private void hideQuickChipsOnceUsed() {
        if (!hasUserInteracted) {
            hasUserInteracted = true;
            quickChipsScroll.setVisibility(GONE);
        }
    }

    private boolean hasDraftText() {
        CharSequence cs = inputField.getText();
        return cs != null && cs.toString().trim().length() > 0;
    }

    private void refreshPrimaryOrb() {
        if (busy) {
            primaryOrbBtn.setBackground(circleDrawable(palette.accentActive, 0));
            primaryOrbBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.STOP, Color.WHITE, density));
            primaryOrbBtn.setContentDescription("停止当前回复");
            return;
        }
        if (voice != null && voice.isListening()) {
            primaryOrbBtn.setBackground(circleDrawable(palette.accentActive, 0));
            primaryOrbBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.STOP, Color.WHITE, density));
            primaryOrbBtn.setContentDescription("结束收音并发送");
            return;
        }
        if (hasDraftText()) {
            primaryOrbBtn.setBackground(circleDrawable(palette.accent, 0));
            primaryOrbBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.SEND, Color.WHITE, density));
            primaryOrbBtn.setContentDescription("发送文字消息");
            return;
        }
        primaryOrbBtn.setBackground(circleDrawable(palette.accent, 0));
        primaryOrbBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.MIC, Color.WHITE, density));
        primaryOrbBtn.setContentDescription("开始语音输入");
    }

    private void handlePrimaryOrbTap() {
        if (busy) {
            cancelActiveRequest();
            voice.stopSpeaking();
            setVisualState(VoiceAuraView.Mode.IDLE, "已停止当前回复");
            refreshPrimaryOrb();
            return;
        }
        if (voice.isListening()) {
            voice.stopListening();
            return;
        }
        if (hasDraftText()) {
            submitInputField();
            return;
        }
        voice.startListening();
    }

    private void loadConnectionAsync() {
        netExecutor.execute(() -> {
            try {
                ChatConnection loaded = ChatConnection.load(appContext);
                this.connection = loaded;
                voice.setConnection(loaded);
                if (loaded != null) {
                    InstalledAppIndex.syncCapabilitiesAsync(appContext, loaded, false);
                } else {
                    main.post(() -> {
                        statusView.setText("尚未配对 BotHeart");
                        replyView.setText("这台手机还没有配对 BotHeart，先点右上角进入主界面完成配对吧。");
                    });
                }
            } catch (Exception e) {
                main.post(() -> statusView.setText("暂时无法读取设备凭据"));
            }
        });
    }

    private void submitInputField() {
        String text = inputField.getText() == null ? "" : inputField.getText().toString().trim();
        if (text.isEmpty() || busy) return;
        inputField.setText("");
        hideQuickChipsOnceUsed();
        userTranscriptView.setVisibility(VISIBLE);
        userTranscriptView.setText(text);
        sendQuery(text);
    }

    private void sendQuery(String queryText) {
        if (queryText == null || queryText.isBlank()) return;
        hideQuickChipsOnceUsed();
        if (busy) cancelActiveRequest();

        // 毫秒级本机直通快路径（纯硬件/媒体/电量短指令，断网/电梯内也秒响应）
        if (capturedPhotoJpeg == null && !includeScreen) {
            LocalFastCommandRouter.Match fast = LocalFastCommandRouter.tryMatch(queryText);
            if (fast != null) {
                PhoneActionExecutor.Result res = PhoneActionExecutor.execute(appContext, fast.actionPayload(), false);
                actionBadgeView.setVisibility(VISIBLE);
                actionBadgeView.setText((res.ok() ? "⚡ " : "✕ ") + res.message());
                replyView.setText(res.message());
                setVisualState(VoiceAuraView.Mode.SPEAKING, "本机极速执行完成");
                voice.resetStreamingSpeech();
                voice.feedStreamingReply(res.message(), true);
                refreshPrimaryOrb();
                return;
            }
        }

        ChatConnection conn = this.connection;
        if (conn == null) {
            try {
                conn = ChatConnection.load(appContext);
                this.connection = conn;
                voice.setConnection(conn);
            } catch (Exception ignored) {
            }
        }
        if (conn == null) {
            setVisualState(VoiceAuraView.Mode.IDLE, "尚未配对");
            replyView.setText("请先在 BotHeart App 里完成设备配对，再唤起我。");
            return;
        }

        final ChatConnection activeConnection = conn;
        final boolean attachScreen = includeScreen || ScreenContextExtractor.shouldAutoAttachScreen(queryText);
        if (attachScreen && (capturedScreen != null || capturedScreenshotJpeg != null)) {
            includeScreen = true;
            refreshScreenChip();
        }
        final String screenText = (attachScreen && capturedScreen != null) ? capturedScreen.text() : "";
        final byte[] photoBytes = capturedPhotoJpeg;
        final byte[] screenshotBytes = photoBytes != null ? photoBytes : (attachScreen ? capturedScreenshotJpeg : null);
        final String imageUploadName = photoBytes != null
                ? ("camera-" + System.currentTimeMillis() + ".jpg")
                : ("screen-" + System.currentTimeMillis() + ".jpg");
        if (photoBytes != null) {
            capturedPhotoJpeg = null;
            photoChip.setVisibility(GONE);
        }

        busy = true;
        actionBadgeView.setVisibility(GONE);
        confirmCard.setVisibility(GONE);
        voice.resetStreamingSpeech();
        setVisualState(VoiceAuraView.Mode.THINKING,
                photoBytes != null ? "正在看照片并思考…"
                        : screenshotBytes != null ? "正在看屏幕并思考…" : "正在思考…");
        replyView.setText("…");
        refreshPrimaryOrb();

        var cancelFlag = new AtomicBoolean(false);
        activeCancel.set(cancelFlag);

        netExecutor.execute(() -> {
            try {
                InstalledAppIndex.syncCapabilitiesAsync(appContext, activeConnection, false);
                String requestId = UUID.randomUUID().toString();
                var body = new JSONObject()
                        .put("text", queryText)
                        .put("request_id", requestId)
                        .put("supports_phone_actions", true);
                if (!screenText.isEmpty()) {
                    body.put("screen_context", screenText);
                }
                if (screenshotBytes != null && screenshotBytes.length > 0 && !cancelFlag.get()) {
                    var uploadBody = new JSONObject()
                            .put("name", imageUploadName)
                            .put("mime", "image/jpeg")
                            .put("data", Base64.encodeToString(screenshotBytes, Base64.NO_WRAP));
                    JSONObject uploaded = activeConnection.call("POST", "attachments", uploadBody);
                    String attachmentId = uploaded.optString("id", "");
                    if (!attachmentId.isEmpty()) {
                        body.put("attachments", new JSONArray().put(attachmentId));
                    }
                }

                final StringBuilder streamBuf = new StringBuilder();
                JSONObject done = activeConnection.callStream("chat/stream", body, event -> {
                    if (cancelFlag.get()) return;
                    String type = event.optString("type", "");
                    if ("delta".equals(type) || "replace".equals(type)) {
                        String piece = event.optString("text", "");
                        if ("replace".equals(type)) {
                            streamBuf.setLength(0);
                        }
                        streamBuf.append(piece);
                        String snapshot = streamBuf.toString();
                        main.post(() -> {
                            replyView.setText(snapshot);
                            replyScroll.post(() -> replyScroll.fullScroll(View.FOCUS_DOWN));
                            voice.feedStreamingReply(snapshot, false);
                        });
                    } else if ("status".equals(type)) {
                        String hint = event.optString("text", "");
                        if (!hint.isEmpty()) main.post(() -> statusView.setText(hint));
                    } else if ("device_action".equals(type)) {
                        JSONObject actionObj = event.optJSONObject("action");
                        if (actionObj != null) {
                            handleIncomingDeviceAction(activeConnection, actionObj);
                        }
                    }
                }, cancelFlag, activeConn::set);

                String finalReply = done.optString("reply", streamBuf.toString());
                ChatSession.notifyExternalMessage();
                main.post(() -> {
                    busy = false;
                    refreshPrimaryOrb();
                    if (!finalReply.isBlank()) {
                        replyView.setText(finalReply);
                        replyScroll.post(() -> replyScroll.fullScroll(View.FOCUS_DOWN));
                        voice.feedStreamingReply(finalReply, true);
                        setVisualState(voice.isMuted() ? VoiceAuraView.Mode.IDLE : VoiceAuraView.Mode.SPEAKING,
                                voice.isMuted() ? "已完成 · 点右侧麦克风继续" : "回复中 · 点此可打断");
                    } else {
                        setVisualState(VoiceAuraView.Mode.IDLE, "已完成");
                    }
                });
            } catch (ChatConnection.StreamCancelled | ChatConnection.StreamCancelledBeforeSend ignored) {
                main.post(() -> {
                    busy = false;
                    setVisualState(VoiceAuraView.Mode.IDLE, "已取消");
                    refreshPrimaryOrb();
                });
            } catch (Exception err) {
                String msg = (err instanceof ChatConnection.Failure f && f.code == 401)
                        ? "设备授权已失效，请重新打开 BotHeart 配对。"
                        : "连接失败，请检查网络后重试。";
                main.post(() -> {
                    busy = false;
                    setVisualState(VoiceAuraView.Mode.IDLE, "请求失败");
                    replyView.setText(msg);
                    refreshPrimaryOrb();
                });
            } finally {
                activeCancel.compareAndSet(cancelFlag, null);
                activeConn.set(null);
            }
        });
    }

    private void handleIncomingDeviceAction(ChatConnection conn, JSONObject actionObj) {
        String requestId = actionObj.optString("request_id", "");
        boolean requiresConfirm = actionObj.optBoolean("requires_confirm", false);
        String summary = actionObj.optString("summary", "执行手机操作");

        if (requiresConfirm) {
            main.post(() -> {
                pendingConfirmRequestId = requestId;
                pendingConfirmAction = actionObj;
                confirmSummaryView.setText(summary);
                confirmCard.setVisibility(VISIBLE);
                statusView.setText("等待你的确认…");
            });
            return;
        }

        main.post(() -> {
            actionBadgeView.setVisibility(VISIBLE);
            actionBadgeView.setText("正在执行：" + summary + "…");
        });
        main.post(() -> {
            PhoneActionExecutor.Result res = PhoneActionExecutor.execute(appContext, actionObj);
            actionBadgeView.setVisibility(VISIBLE);
            actionBadgeView.setText((res.ok() ? "✓ " : "✕ ") + res.message());
            PhoneActionExecutor.postResultAsync(conn, requestId, res);
        });
    }

    private void resolveConfirm(boolean approved) {
        String rid = pendingConfirmRequestId;
        JSONObject actionObj = pendingConfirmAction;
        pendingConfirmRequestId = null;
        pendingConfirmAction = null;
        confirmCard.setVisibility(GONE);
        if (rid == null || rid.isEmpty() || actionObj == null) return;
        ChatConnection conn = this.connection;
        if (!approved) {
            actionBadgeView.setVisibility(VISIBLE);
            actionBadgeView.setText("✕ 已取消操作");
            PhoneActionExecutor.postResultAsync(conn, rid, new PhoneActionExecutor.Result(false, "主人取消了该操作。", null));
            return;
        }
        PhoneActionExecutor.Result res = PhoneActionExecutor.execute(appContext, actionObj, true);
        actionBadgeView.setVisibility(VISIBLE);
        actionBadgeView.setText((res.ok() ? "✓ " : "✕ ") + res.message());
        PhoneActionExecutor.postResultAsync(conn, rid, res);
    }

    private void cancelActiveRequest() {
        AtomicBoolean flag = activeCancel.getAndSet(null);
        if (flag != null) flag.set(true);
        HttpsURLConnection conn = activeConn.getAndSet(null);
        if (conn != null) {
            var t = new Thread(() -> {
                try { conn.disconnect(); } catch (Exception ignored) {}
            }, "assistant-cancel");
            t.setDaemon(true);
            t.start();
        }
        busy = false;
    }

    private void toggleAutoContinue() {
        autoContinue = !autoContinue;
        AssistantStatusHelper.setAutoContinueEnabled(appContext, autoContinue);
        refreshAutoContinueButton();
        statusView.setText(autoContinue ? "已开启连续对话" : "已关闭连续对话");
    }

    private void refreshAutoContinueButton() {
        if (autoContinue) {
            autoContinueBtn.setBackground(circleDrawable(palette.accentSoft, withAlpha(palette.accent, 90)));
            autoContinueBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.AUTO_LOOP, palette.accent, density));
        } else {
            autoContinueBtn.setBackground(circleDrawable(palette.iconBtnBg, 0));
            autoContinueBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.AUTO_LOOP, palette.textMuted, density));
        }
    }

    private void triggerCameraSnap() {
        voice.stopListening();
        voice.stopSpeaking();
        host.onRequestCameraSnap();
    }

    private void toggleMute() {
        voice.setMuted(!voice.isMuted());
        refreshMuteButton();
        statusView.setText(voice.isMuted() ? "已静音，仅文字回复" : "已开启语音播报");
    }

    private void refreshMuteButton() {
        boolean muted = voice.isMuted();
        if (muted) {
            muteBtn.setBackground(circleDrawable(palette.iconBtnBg, 0));
            muteBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.SPEAKER_OFF, palette.textMuted, density));
        } else {
            muteBtn.setBackground(circleDrawable(palette.iconBtnBg, 0));
            muteBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.SPEAKER_ON, palette.textPrimary, density));
        }
    }

    private void refreshScreenChip() {
        boolean hasText = capturedScreen != null && capturedScreen.hasContent();
        boolean hasShot = capturedScreenshotJpeg != null && capturedScreenshotJpeg.length > 0;
        if (!hasText && !hasShot) {
            screenChip.setVisibility(GONE);
            return;
        }
        screenChip.setVisibility(VISIBLE);
        String appName = (capturedScreen != null && !capturedScreen.appLabel().isEmpty())
                ? capturedScreen.appLabel() : "当前页面";
        if (includeScreen) {
            screenChip.setText("已附带当前屏幕（" + appName + (hasShot ? " · 含截图" : "") + "）");
            screenChip.setTextColor(palette.accent);
            screenChip.setBackground(roundRect(palette.accentSoft, dp(14), dp(14), dp(14), dp(14), palette.accent));
        } else {
            screenChip.setText("附带当前屏幕（" + appName + "）· 点此开启");
            screenChip.setTextColor(palette.textSecondary);
            screenChip.setBackground(roundRect(palette.chipBg, dp(14), dp(14), dp(14), dp(14), palette.chipBorder));
        }
    }

    private void openFullChat() {
        dismissOverlay();
        var intent = new Intent(appContext, ComposeActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        appContext.startActivity(intent);
        host.onRequestOpenChat();
    }

    private void dismissOverlay() {
        voice.stopListening();
        voice.stopSpeaking();
        host.onDismissRequested();
    }

    private ImageView makeHeaderIconButton(Context ctx, AssistantIcons.Kind kind, String desc) {
        var iv = new ImageView(ctx);
        iv.setScaleType(ImageView.ScaleType.CENTER_INSIDE);
        iv.setPadding(dp(9), dp(9), dp(9), dp(9));
        iv.setBackground(circleDrawable(palette.iconBtnBg, 0));
        iv.setImageDrawable(AssistantIcons.create(kind, palette.textPrimary, density));
        iv.setContentDescription(desc);
        return iv;
    }

    private TextView makePillButton(Context ctx, String label, int bgColor, int textColor) {
        var btn = new TextView(ctx);
        btn.setText(label);
        btn.setTextColor(textColor);
        btn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        btn.setPadding(dp(14), dp(8), dp(14), dp(8));
        btn.setBackground(roundRect(bgColor, dp(22), dp(22), dp(22), dp(22), 0));
        return btn;
    }

    private GradientDrawable roundRect(int fill, float tl, float tr, float br, float bl, int strokeColor) {
        var d = new GradientDrawable();
        d.setColor(fill);
        d.setCornerRadii(new float[]{tl, tl, tr, tr, br, br, bl, bl});
        if (strokeColor != 0) d.setStroke(dp(1), strokeColor);
        return d;
    }

    private GradientDrawable circleDrawable(int fill, int strokeColor) {
        var d = new GradientDrawable();
        d.setShape(GradientDrawable.OVAL);
        d.setColor(fill);
        if (strokeColor != 0) d.setStroke(Math.max(1, Math.round(1.5f * density)), strokeColor);
        return d;
    }

    private static int withAlpha(int color, int alpha) {
        return Color.argb(Math.max(0, Math.min(255, alpha)), Color.red(color), Color.green(color), Color.blue(color));
    }

    private LinearLayout.LayoutParams lpMatchWrap(int l, int t, int r, int b) {
        var lp = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.setMargins(l, t, r, b);
        return lp;
    }

    private LinearLayout.LayoutParams lpWrap(int l, int t, int r, int b) {
        var lp = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.setMargins(l, t, r, b);
        return lp;
    }

    private LinearLayout.LayoutParams lpFixed(int w, int h, int l, int t, int r, int b) {
        var lp = new LinearLayout.LayoutParams(w, h);
        lp.setMargins(l, t, r, b);
        return lp;
    }

    private int dp(int value) {
        return Math.round(value * density);
    }

    private static final class MaxHeightScrollView extends ScrollView {
        private final int maxHeightPx;

        MaxHeightScrollView(Context context, int maxHeightPx) {
            super(context);
            this.maxHeightPx = maxHeightPx;
        }

        @Override
        protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
            int capped = MeasureSpec.makeMeasureSpec(maxHeightPx, MeasureSpec.AT_MOST);
            super.onMeasure(widthMeasureSpec, capped);
        }
    }
}
