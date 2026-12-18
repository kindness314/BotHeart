package org.botheart.companion;

import android.animation.ValueAnimator;
import android.content.Context;
import android.content.Intent;
import android.content.res.ColorStateList;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Outline;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.InsetDrawable;
import android.graphics.drawable.RippleDrawable;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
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
import java.util.LinkedHashSet;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * 「心」旗舰级语音与识屏悬浮卡片视图（v0.11.0 联审加固版）。
 *
 * 安全与体验契约（对齐 BOTHEART_UI.md + 双轨联审共识）：
 * 1. 锁屏零隐私泄露：锁屏态仅放行本机无害快路径，私聊/拍图需先解锁；隐藏与切锁即清空历史正文与草稿。
 * 2. 高危确认严格绑定与倒计时：通知回复/拨号/短信使用本机核验摘要与完整正文，按服务端有效期自动失效并防重放。
 * 3. 识屏隐私绝对优先：开关关闭时绝不静默上传截图，仅在用户主动点亮后单轮附带；异步截图绑会话代际防串扰。
 * 4. 明暗双极性、48dp 触控热区、≥4.5:1 确认键对比度、四边安全区与 680dp 宽上限、TalkBack 语义播报。
 */
public final class AssistantOverlayView extends FrameLayout {
    private static final AtomicInteger ACTIVE_SESSIONS = new AtomicInteger(0);
    private static final AtomicInteger SHOWN_SEQ = new AtomicInteger(0);

    public static boolean isAnySessionVisible() {
        return ACTIVE_SESSIONS.get() > 0;
    }

    public static int lastShownSeq() {
        return SHOWN_SEQ.get();
    }

    public interface HostCallbacks {
        void onDismissRequested();
        default void onRequestOpenChat() {}
        default void onRequestCameraSnap() {}
        /** fail-closed：未实现真实解锁能力的宿主绝不直接放行回调，防锁屏越权与递归。 */
        default void onRequestUnlock(Runnable onUnlocked) {}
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
        final int confirmOkText;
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
        final int rippleColor;

        Palette(boolean dark) {
            this.dark = dark;
            if (dark) {
                scrim = Color.argb(136, 6, 8, 12);
                sheetBg = withAlpha(CompanionColorTokens.DARK_SURFACE, 246);
                sheetBorder = Color.argb(42, 255, 255, 255);
                dockBg = CompanionColorTokens.DARK_SURFACE_VARIANT;
                dockBorder = Color.argb(32, 255, 255, 255);
                chipBg = CompanionColorTokens.DARK_SURFACE_VARIANT;
                chipBorder = Color.argb(30, 255, 255, 255);
                accent = CompanionColorTokens.DARK_PRIMARY;
                accentActive = Color.rgb(214, 62, 96);
                accentSoft = withAlpha(CompanionColorTokens.DARK_PRIMARY, 46);
                confirmOkText = CompanionColorTokens.DARK_ON_PRIMARY; // 对比度 > 5.7:1
                cyan = CompanionColorTokens.DARK_SECONDARY_STEEL;
                cyanSoft = withAlpha(CompanionColorTokens.DARK_SECONDARY_STEEL, 40);
                okText = Color.rgb(92, 214, 158);
                okBg = Color.argb(38, 74, 201, 140);
                warnBg = Color.rgb(48, 28, 34);
                warnBorder = CompanionColorTokens.DARK_PRIMARY;
                warnTitle = Color.rgb(255, 178, 194);
                textPrimary = CompanionColorTokens.DARK_ON_SURFACE;
                textSecondary = Color.rgb(214, 211, 218);
                textMuted = CompanionColorTokens.DARK_ON_SURFACE_VARIANT;
                handleColor = Color.argb(72, 255, 255, 255);
                idleLine = Color.argb(56, 162, 159, 170);
                iconBtnBg = Color.argb(24, 255, 255, 255);
                rippleColor = Color.argb(48, 255, 255, 255);
            } else {
                scrim = Color.argb(92, 24, 20, 24);
                sheetBg = withAlpha(CompanionColorTokens.LIGHT_BACKGROUND, 248);
                sheetBorder = withAlpha(CompanionColorTokens.LIGHT_PRIMARY, 36);
                dockBg = CompanionColorTokens.LIGHT_SURFACE_VARIANT;
                dockBorder = CompanionColorTokens.LIGHT_OUTLINE_VARIANT;
                chipBg = CompanionColorTokens.LIGHT_SURFACE_VARIANT;
                chipBorder = CompanionColorTokens.LIGHT_OUTLINE_VARIANT;
                accent = CompanionColorTokens.LIGHT_PRIMARY;
                accentActive = Color.rgb(198, 42, 78);
                accentSoft = withAlpha(CompanionColorTokens.LIGHT_PRIMARY, 34);
                confirmOkText = Color.WHITE; // 对比度 ~6.6:1
                cyan = CompanionColorTokens.LIGHT_CYAN_ACCENT;
                cyanSoft = withAlpha(CompanionColorTokens.LIGHT_CYAN_ACCENT, 30);
                okText = Color.rgb(25, 122, 79);
                okBg = Color.rgb(230, 245, 238);
                warnBg = CompanionColorTokens.LIGHT_ERROR_CONTAINER;
                warnBorder = CompanionColorTokens.LIGHT_ERROR;
                warnTitle = CompanionColorTokens.LIGHT_ON_ERROR_CONTAINER;
                textPrimary = CompanionColorTokens.LIGHT_ON_SURFACE;
                textSecondary = Color.rgb(66, 60, 72);
                textMuted = CompanionColorTokens.LIGHT_ON_SURFACE_VARIANT;
                handleColor = Color.argb(68, 96, 86, 94);
                idleLine = Color.argb(60, 130, 118, 126);
                iconBtnBg = CompanionColorTokens.LIGHT_SURFACE_VARIANT;
                rippleColor = withAlpha(CompanionColorTokens.LIGHT_PRIMARY, 36);
            }
        }
    }

    private final Context appContext;
    private final HostCallbacks host;
    private final Palette palette;
    private final float density;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService netExecutor = Executors.newSingleThreadExecutor();
    private final ExecutorService actionExecutor = Executors.newSingleThreadExecutor();
    private final AssistantVoiceController voice;
    private volatile String activePhoneTaskId = null;
    private volatile String pendingTakeoverTaskId = null;
    private final AtomicReference<AtomicBoolean> activeCancel = new AtomicReference<>(null);
    private final AtomicReference<HttpsURLConnection> activeConn = new AtomicReference<>(null);
    private final AtomicInteger sessionGen = new AtomicInteger(0);
    private final AtomicInteger requestGen = new AtomicInteger(0);
    private final Set<String> terminalActionIds = new LinkedHashSet<>();

    private final View ambientGlowView;
    private final MaxWidthLinearLayout sheet;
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
    private boolean capturedScreenBlocked = false;
    private byte[] capturedScreenshotJpeg;
    private byte[] capturedPhotoJpeg;
    private boolean includeScreen = false;
    private boolean autoContinue;
    private boolean sessionVisible = false;
    private boolean destroyed = false;
    private boolean countedVisible = false;
    private boolean busy = false;
    private boolean hasUserInteracted = false;
    private String pendingConfirmRequestId;
    private JSONObject pendingConfirmAction;
    private HeartNotificationListener.ReplyTarget pendingConfirmBoundNotice;
    private long pendingConfirmDeadlineMs = 0L;
    private Runnable confirmTimeoutRunnable;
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

        // 底部全宽氛围光晕（仅在聆听/思考/播报时柔和亮起）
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

        // 悬浮圆角岛主卡片（宽屏/平板最大宽 680dp，对齐 BOTHEART_UI.md §5.1）
        sheet = new MaxWidthLinearLayout(context, dp(680));
        sheet.setOrientation(LinearLayout.VERTICAL);
        sheet.setBackground(roundRect(palette.sheetBg, dp(28), dp(28), dp(28), dp(28), palette.sheetBorder));
        sheet.setPadding(dp(16), dp(8), dp(16), dp(14));
        sheet.setElevation(dp(18));
        sheet.setClickable(true);
        sheet.setClipToOutline(true);

        var sheetParams = new LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        sheetParams.gravity = Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL;
        sheetParams.leftMargin = dp(10);
        sheetParams.rightMargin = dp(10);
        sheetParams.topMargin = dp(16);
        sheetParams.bottomMargin = dp(12);
        addView(sheet, sheetParams);

        // 四边安全区与软键盘统一归属（顶部状态栏/挖孔、横屏左右、底部导航栏/IME）
        setOnApplyWindowInsetsListener((v, insets) -> {
            var sys = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            int imeBottom = insets.getInsets(WindowInsets.Type.ime()).bottom;
            var lp = (LayoutParams) sheet.getLayoutParams();
            lp.topMargin = sys.top + dp(10);
            lp.leftMargin = Math.max(dp(10), sys.left + dp(8));
            lp.rightMargin = Math.max(dp(10), sys.right + dp(8));
            lp.bottomMargin = Math.max(sys.bottom, imeBottom) + dp(10);
            sheet.setLayoutParams(lp);
            return insets;
        });

        // 顶部拖拽区（支持下拉手势收起）
        var dragZone = new FrameLayout(context);
        dragZone.setPadding(0, dp(2), 0, dp(8));
        var handle = new View(context);
        handle.setBackground(roundRect(palette.handleColor, dp(3), dp(3), dp(3), dp(3), 0));
        var handleLp = new FrameLayout.LayoutParams(dp(38), dp(4));
        handleLp.gravity = Gravity.CENTER_HORIZONTAL;
        dragZone.addView(handle, handleLp);
        attachSwipeToDismiss(dragZone);
        sheet.addView(dragZone, lpMatchWrap(0, 0, 0, 0));

        // 单行顶栏：头像光环 + 名字/状态 + 4 枚 48dp 触控热区矢量图标键
        var header = new LinearLayout(context);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        header.setMinimumHeight(dp(48));
        attachSwipeToDismiss(header);
        sheet.addView(header, lpMatchWrap(0, 0, 0, dp(8)));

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
        statusView.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        titleCol.addView(statusView);

        autoContinue = AssistantStatusHelper.isAutoContinueEnabled(appContext);
        autoContinueBtn = makeHeaderIconButton(context, AssistantIcons.Kind.AUTO_LOOP, "连续对话");
        autoContinueBtn.setOnClickListener(v -> toggleAutoContinue());
        header.addView(autoContinueBtn, lpFixed(dp(48), dp(48), 0, 0, 0, 0));

        muteBtn = makeHeaderIconButton(context, AssistantIcons.Kind.SPEAKER_ON, "语音播报");
        muteBtn.setOnClickListener(v -> toggleMute());
        header.addView(muteBtn, lpFixed(dp(48), dp(48), 0, 0, 0, 0));

        var openAppBtn = makeHeaderIconButton(context, AssistantIcons.Kind.OPEN_CHAT, "进入完整对话");
        openAppBtn.setOnClickListener(v -> openFullChat());
        header.addView(openAppBtn, lpFixed(dp(48), dp(48), 0, 0, 0, 0));

        var closeBtn = makeHeaderIconButton(context, AssistantIcons.Kind.CLOSE, "收起语音助理");
        closeBtn.setOnClickListener(v -> dismissOverlay());
        header.addView(closeBtn, lpFixed(dp(48), dp(48), 0, 0, 0, 0));

        // 屏幕上下文胶囊（隐私优先：默认关闭，用户主动点亮才附带）
        screenChip = new TextView(context);
        screenChip.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f);
        screenChip.setPadding(dp(12), dp(10), dp(12), dp(10));
        screenChip.setMinHeight(dp(48));
        screenChip.setGravity(Gravity.CENTER_VERTICAL);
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
        photoChip.setPadding(dp(12), dp(8), dp(12), dp(8));
        photoChip.setMinHeight(dp(40));
        photoChip.setGravity(Gravity.CENTER_VERTICAL);
        photoChip.setTextColor(palette.accent);
        photoChip.setBackground(rippleOf(roundRect(palette.accentSoft, dp(14), dp(14), dp(14), dp(14), palette.accent)));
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
        actionBadgeView.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        actionBadgeView.setVisibility(GONE);
        sheet.addView(actionBadgeView, lpWrap(0, 0, 0, dp(8)));

        // 高风险动作二次确认卡（独立可滚摘要 + 48dp 高对比按钮）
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

        var confirmSummaryScroll = new MaxHeightScrollView(context, dp(120));
        confirmSummaryScroll.setVerticalScrollBarEnabled(false);
        confirmSummaryView = new TextView(context);
        confirmSummaryView.setTextColor(palette.textPrimary);
        confirmSummaryView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f);
        confirmSummaryView.setLineSpacing(dp(2), 1.08f);
        confirmSummaryScroll.addView(confirmSummaryView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        confirmCard.addView(confirmSummaryScroll, lpMatchWrap(0, dp(4), 0, dp(12)));

        var confirmBtns = new LinearLayout(context);
        confirmBtns.setOrientation(LinearLayout.HORIZONTAL);
        confirmCard.addView(confirmBtns, lpMatchWrap(0, 0, 0, 0));

        var confirmOkBtn = makePillButton(context, "确认执行", palette.accent, palette.confirmOkText);
        confirmOkBtn.setGravity(Gravity.CENTER);
        confirmOkBtn.setTypeface(Typeface.DEFAULT_BOLD);
        confirmOkBtn.setOnClickListener(v -> resolveConfirm(true));
        confirmBtns.addView(confirmOkBtn, new LinearLayout.LayoutParams(0, dp(48), 1f));

        var confirmCancelBtn = makePillButton(context, "取消", palette.dockBg, palette.textSecondary);
        confirmCancelBtn.setGravity(Gravity.CENTER);
        confirmCancelBtn.setOnClickListener(v -> resolveConfirm(false));
        var cancelLp = new LinearLayout.LayoutParams(0, dp(48), 1f);
        cancelLp.leftMargin = dp(8);
        confirmBtns.addView(confirmCancelBtn, cancelLp);

        // 「心」回复展示区（受最大高度与父容器剩余空间双重保护的可滚动容器）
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
        replyView.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        replyScroll.addView(replyView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // 首次唤起时的轻量快捷建议芯片（40dp 触控高，点击或开口后隐退）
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
            chip.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f);
            chip.setGravity(Gravity.CENTER);
            chip.setMinHeight(dp(40));
            chip.setPadding(dp(14), dp(8), dp(14), dp(8));
            chip.setBackground(rippleOf(roundRect(palette.chipBg, dp(20), dp(20), dp(20), dp(20), palette.chipBorder)));
            chip.setOnClickListener(v -> {
                userTranscriptView.setVisibility(VISIBLE);
                userTranscriptView.setText(query);
                sendQuery(query);
            });
            chipsRow.addView(chip, lpWrap(i == 0 ? 0 : dp(8), 0, 0, 0));
        }
        quickChipsScroll.addView(chipsRow, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        sheet.addView(quickChipsScroll, lpMatchWrap(0, 0, 0, dp(6)));

        // 流体双色声波状态舞台（48dp 舒适点击高度，点按启停/打断）
        voiceAuraView = new VoiceAuraView(context);
        voiceAuraView.setPalette(palette.accent, palette.cyan, palette.idleLine);
        voiceAuraView.setContentDescription("语音状态波形，点按可切换说话或停止");
        voiceAuraView.setOnClickListener(v -> handlePrimaryOrbTap());
        sheet.addView(voiceAuraView, lpFixed(ViewGroup.LayoutParams.MATCH_PARENT, dp(48), 0, 0, 0, dp(8)));

        // 统一底部胶囊输入坞（左 48dp 拍图 + 宽敞输入框 + 右 48dp 智能主动作球）
        var dock = new LinearLayout(context);
        dock.setOrientation(LinearLayout.HORIZONTAL);
        dock.setGravity(Gravity.CENTER_VERTICAL);
        dock.setBackground(roundRect(palette.dockBg, dp(28), dp(28), dp(28), dp(28), palette.dockBorder));
        dock.setPadding(dp(4), dp(4), dp(4), dp(4));
        dock.setMinimumHeight(dp(56));
        sheet.addView(dock, lpMatchWrap(0, 0, 0, 0));

        var snapBtn = new ImageView(context);
        snapBtn.setScaleType(ImageView.ScaleType.CENTER_INSIDE);
        snapBtn.setPadding(dp(12), dp(12), dp(12), dp(12));
        snapBtn.setBackground(rippleOf(new InsetDrawable(circleDrawable(Color.TRANSPARENT, 0), dp(2))));
        snapBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.CAMERA, palette.textSecondary, density));
        snapBtn.setContentDescription("拍图问心");
        snapBtn.setOnClickListener(v -> triggerCameraSnap());
        dock.addView(snapBtn, lpFixed(dp(48), dp(48), 0, 0, dp(2), 0));

        inputField = new EditText(context);
        inputField.setHint("问点什么，或直接说…");
        inputField.setHintTextColor(palette.textMuted);
        inputField.setTextColor(palette.textPrimary);
        inputField.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        inputField.setSingleLine(true);
        inputField.setImeOptions(EditorInfo.IME_ACTION_SEND);
        inputField.setBackground(null);
        inputField.setPadding(dp(4), dp(10), dp(8), dp(10));
        inputField.setMinHeight(dp(48));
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
        primaryOrbBtn.setPadding(dp(12), dp(12), dp(12), dp(12));
        primaryOrbBtn.setContentDescription("语音输入");
        primaryOrbBtn.setOnClickListener(v -> handlePrimaryOrbTap());
        dock.addView(primaryOrbBtn, lpFixed(dp(48), dp(48), dp(4), 0, 0, 0));

        voice = new AssistantVoiceController(appContext, new AssistantVoiceController.Listener() {
            @Override
            public void onListeningStateChanged(boolean listening, String statusHint) {
                if (!sessionVisible || destroyed) return;
                if (listening) {
                    setVisualState(VoiceAuraView.Mode.LISTENING,
                            statusHint.isEmpty() ? "聆听中…" : statusHint);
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
                if (!sessionVisible || destroyed) return;
                voiceAuraView.setRmsLevel(level);
                if (voice.isListening()) {
                    ambientGlowView.setAlpha(0.45f + Math.min(0.55f, level * 0.65f));
                }
            }

            @Override
            public void onPartialTranscript(String text) {
                if (!sessionVisible || destroyed) return;
                hideQuickChipsOnceUsed();
                userTranscriptView.setVisibility(VISIBLE);
                userTranscriptView.setText("“" + text + "”");
            }

            @Override
            public void onFinalTranscript(String text) {
                if (!sessionVisible || destroyed) return;
                hideQuickChipsOnceUsed();
                userTranscriptView.setVisibility(VISIBLE);
                userTranscriptView.setText(text);
                sendQuery(text);
            }

            @Override
            public void onRecognitionError(String message) {
                if (!sessionVisible || destroyed) return;
                setVisualState(VoiceAuraView.Mode.IDLE, message);
                refreshPrimaryOrb();
            }

            @Override
            public void onSpeakingChanged(boolean speaking) {
                if (!sessionVisible || destroyed) return;
                if (speaking) {
                    WakeWordService.setBargeInCallback(appContext, () -> {
                        if (!sessionVisible || destroyed) return;
                        voice.stopSpeaking();
                        voice.startListening(false);
                    });
                    if (!busy) {
                        setVisualState(VoiceAuraView.Mode.SPEAKING, "回复中 · 点此或喊「小心小心」打断");
                    }
                } else {
                    WakeWordService.setBargeInCallback(appContext, null);
                    if (!busy && !voice.isListening()) {
                        setVisualState(VoiceAuraView.Mode.IDLE, "随时听你说");
                    }
                }
                refreshPrimaryOrb();
            }

            @Override
            public void onPlaybackAllDone() {
                if (sessionVisible && !destroyed && autoContinue && !busy && !voice.isListening()
                        && pendingConfirmRequestId == null) {
                    main.postDelayed(() -> {
                        if (sessionVisible && !destroyed && autoContinue && !busy && !voice.isListening()
                                && pendingConfirmRequestId == null) {
                            voice.startListening(false);
                        }
                    }, 360L);
                }
            }
        });

        refreshAutoContinueButton();
        refreshMuteButton();
        refreshPrimaryOrb();
    }

    public int currentSessionGen() {
        return sessionGen.get();
    }

    public void onSessionShown(boolean autoListen) {
        onSessionShown(autoListen, false);
    }

    public void onSessionShown(boolean autoListen, boolean fromWakeWord) {
        if (destroyed) return;
        // R2-P0-2：重复唤起（含 singleInstance onNewIntent）先彻底清零上一轮请求、确认卡与附件
        cancelActiveRequest();
        resolveConfirm(false);
        voice.cancelListening();
        voice.stopSpeaking();
        capturedScreen = null;
        capturedScreenBlocked = false;
        capturedScreenshotJpeg = null;
        capturedPhotoJpeg = null;
        includeScreen = false;
        photoChip.setVisibility(GONE);
        refreshScreenChip();

        sessionGen.incrementAndGet();
        SHOWN_SEQ.incrementAndGet();
        if (!countedVisible) {
            countedVisible = true;
            ACTIVE_SESSIONS.incrementAndGet();
        }
        WakeWordService.cancelWakeFallbackNotification(appContext);
        if (fromWakeWord) {
            long wakeLatencyMs = WakeWordService.consumeWakeOverlayLatencyMs();
            if (wakeLatencyMs >= 0L) {
                VoiceMetrics.recordWakeOverlayLatency(appContext, wakeLatencyMs);
            }
        }
        sessionVisible = true;
        resetVisualConversationState();
        voiceAuraView.setActiveVisible(true);
        animateSheetEntrance();
        loadConnectionAsync();
        if (autoListen && !busy && AssistantStatusHelper.isAutoListenEnabled(appContext)) {
            if (fromWakeWord) {
                // One-Shot 无缝交接：零额外延迟，由 LocalStreamingAsr.start 立即接管并排空桥接音频
                voice.startListening(true);
            } else {
                WakeWordService.setMicYielded(true);
                main.postDelayed(() -> {
                    if (sessionVisible && !destroyed && !busy && !voice.isListening()) {
                        voice.startListening(false);
                    }
                }, 40L);
            }
        } else {
            WakeWordService.setMicYielded(true);
        }
    }

    private void resetVisualConversationState() {
        sheet.setTranslationY(0f);
        sheet.setAlpha(1f);
        hasUserInteracted = false;
        quickChipsScroll.setVisibility(VISIBLE);
        userTranscriptView.setVisibility(GONE);
        userTranscriptView.setText("");
        actionBadgeView.setVisibility(GONE);
        actionBadgeView.setText("");
        inputField.setText("");
        boolean locked = PhoneActionExecutor.isDeviceLocked(appContext);
        replyView.setText(locked ? "锁屏快捷模式：可开关手电筒、切歌或查电量。" : "我在呢，直接说就好。");
        setVisualState(VoiceAuraView.Mode.IDLE, locked ? "锁屏模式 · 仅本机快捷指令" : "随时听你说");
    }

    public void setCapturedScreen(ScreenContextExtractor.ExtractedScreen screen) {
        final int gen = sessionGen.get();
        main.post(() -> {
            if (!sessionVisible || destroyed || gen != sessionGen.get()) return;
            if (screen != null && screen.blockedSensitive()) {
                // R2-P0-6：命中银行/支付/密码等敏感应用时，同步丢弃独立截图通道并彻底隐藏识屏入口
                this.capturedScreenBlocked = true;
                this.capturedScreen = null;
                this.capturedScreenshotJpeg = null;
                this.includeScreen = false;
                refreshScreenChip();
                return;
            }
            this.capturedScreen = screen;
            refreshScreenChip();
        });
    }

    public void setCapturedScreenshot(Bitmap bitmap) {
        if (bitmap == null || destroyed || capturedScreenBlocked) return;
        final int gen = sessionGen.get();
        try {
            netExecutor.execute(() -> {
                byte[] jpeg = ScreenContextExtractor.compressScreenshot(bitmap);
                if (jpeg != null && jpeg.length > 0) {
                    main.post(() -> {
                        if (!sessionVisible || destroyed || gen != sessionGen.get() || capturedScreenBlocked) return;
                        this.capturedScreenshotJpeg = jpeg;
                        refreshScreenChip();
                    });
                }
            });
        } catch (Exception ignored) {
        }
    }

    public void setCapturedPhoto(byte[] jpegBytes) {
        setCapturedPhoto(jpegBytes, sessionGen.get());
    }

    public void setCapturedPhoto(byte[] jpegBytes, int expectedSessionGen) {
        main.post(() -> {
            if (!sessionVisible || destroyed || expectedSessionGen != sessionGen.get()) return;
            this.capturedPhotoJpeg = jpegBytes;
            if (jpegBytes != null && jpegBytes.length > 0) {
                hideQuickChipsOnceUsed();
                photoChip.setText("已附带实拍照片（" + Math.max(1, jpegBytes.length / 1024) + " KB）· 点此移除");
                photoChip.setVisibility(VISIBLE);
                statusView.setText("照片已就绪，直接说话问我吧");
                if (!busy && !voice.isListening()) {
                    voice.startListening(false);
                }
            } else {
                photoChip.setVisibility(GONE);
            }
        });
    }

    public void onSessionHidden() {
        sessionGen.incrementAndGet();
        requestGen.incrementAndGet();
        if (countedVisible) {
            countedVisible = false;
            if (ACTIVE_SESSIONS.decrementAndGet() < 0) {
                ACTIVE_SESSIONS.set(0);
            }
        }
        sessionVisible = false;
        voiceAuraView.setActiveVisible(false);
        ambientGlowView.animate().cancel();
        ambientGlowView.setAlpha(0f);
        sheet.animate().cancel();
        sheet.setTranslationY(0f);
        sheet.setAlpha(1f);
        cancelActiveRequest();
        AssistantWindowHost.exitMiniPillMode();
        // P0-7：关闭浮层一律取消并丢弃当前未完成语音，绝不后台静默发送
        voice.cancelListening();
        voice.stopSpeaking();
        resolveConfirm(false);
        capturedScreen = null;
        capturedScreenBlocked = false;
        capturedScreenshotJpeg = null;
        capturedPhotoJpeg = null;
        photoChip.setVisibility(GONE);
        includeScreen = false;
        refreshScreenChip();
        // P0-1 / UI-03：隐藏即清零私人回复、转写、回执与草稿，防止锁屏再唤泄漏上一轮内容
        userTranscriptView.setVisibility(GONE);
        userTranscriptView.setText("");
        actionBadgeView.setVisibility(GONE);
        actionBadgeView.setText("");
        inputField.setText("");
        replyView.setText("");
        WakeWordService.setBargeInCallback(appContext, null);
        WakeWordService.clearOneShotAudio();
        WakeWordService.setMicYielded(false);
    }

    public void destroy() {
        if (destroyed) return;
        destroyed = true;
        onSessionHidden();
        voice.destroy();
        netExecutor.shutdownNow();
        actionExecutor.shutdownNow();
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
                case MotionEvent.ACTION_UP -> {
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
                    v.performClick();
                    return false;
                }
                case MotionEvent.ACTION_CANCEL -> {
                    // P1-13：系统打断手势（来电/通知）永远复位回弹，绝不误关浮层
                    draggingSheet = false;
                    sheet.animate().translationY(0f).alpha(1f).setDuration(180L).start();
                    return true;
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
            primaryOrbBtn.setBackground(rippleOf(new InsetDrawable(circleDrawable(palette.accentActive, 0), dp(2))));
            primaryOrbBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.STOP, Color.WHITE, density));
            primaryOrbBtn.setContentDescription("停止当前回复");
            return;
        }
        if (voice != null && voice.isListening()) {
            primaryOrbBtn.setBackground(rippleOf(new InsetDrawable(circleDrawable(palette.accentActive, 0), dp(2))));
            primaryOrbBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.STOP, Color.WHITE, density));
            primaryOrbBtn.setContentDescription("结束收音并发送");
            return;
        }
        if (hasDraftText()) {
            primaryOrbBtn.setBackground(rippleOf(new InsetDrawable(circleDrawable(palette.accent, 0), dp(2))));
            primaryOrbBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.SEND, palette.confirmOkText, density));
            primaryOrbBtn.setContentDescription("发送文字消息");
            return;
        }
        primaryOrbBtn.setBackground(rippleOf(new InsetDrawable(circleDrawable(palette.accent, 0), dp(2))));
        primaryOrbBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.MIC, palette.confirmOkText, density));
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
        voice.startListening(false);
    }

    private void loadConnectionAsync() {
        if (destroyed || netExecutor.isShutdown()) return;
        try {
            netExecutor.execute(() -> {
                try {
                    ChatConnection loaded = ChatConnection.load(appContext);
                    this.connection = loaded;
                    voice.setConnection(loaded);
                    if (loaded != null) {
                        InstalledAppIndex.syncCapabilitiesAsync(appContext, loaded, false);
                    } else {
                        main.post(() -> {
                            if (!sessionVisible || destroyed) return;
                            statusView.setText("尚未配对 BotHeart");
                            replyView.setText("这台手机还没有配对 BotHeart，先点右上角进入主界面完成配对吧。");
                        });
                    }
                } catch (Exception e) {
                    main.post(() -> {
                        if (sessionVisible && !destroyed) statusView.setText("暂时无法读取设备凭据");
                    });
                }
            });
        } catch (Exception ignored) {
        }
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
        if (destroyed || !sessionVisible || queryText == null || queryText.isBlank()) return;
        HeartAccessibilityService.clearEmergencyStop();
        activePhoneTaskId = null;
        pendingTakeoverTaskId = null;
        hideQuickChipsOnceUsed();
        if (busy) cancelActiveRequest();
        resolveConfirm(false);

        // 毫秒级本机直通快路径（纯硬件/媒体/电量/闹钟/开应用短指令，锁屏/断网/电梯内安全秒响应）
        if (capturedPhotoJpeg == null && !includeScreen) {
            LocalFastCommandRouter.Match fast = LocalFastCommandRouter.tryMatch(appContext, queryText);
            if (fast != null) {
                VoiceMetrics.recordFastPathHit(appContext);
                voice.markTurnStarted();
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

        // P0-1：锁屏态严禁直接发起主人云端私聊/记忆查询/高危控机，先唤起系统解锁后再续发
        if (PhoneActionExecutor.isDeviceLocked(appContext)) {
            setVisualState(VoiceAuraView.Mode.IDLE, "请先解锁后继续");
            replyView.setText("锁屏状态下仅支持本机手电筒、切歌与查电量；解锁后即可继续和「心」私聊。");
            host.onRequestUnlock(() -> {
                if (sessionVisible && !destroyed && !PhoneActionExecutor.isDeviceLocked(appContext)) {
                    sendQuery(queryText);
                }
            });
            return;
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
        // P0-5：用户明确关闭识屏开关拥有最高优先级，绝不因宽泛关键词静默上传截图
        final boolean attachScreen = includeScreen;
        if (!attachScreen
                && ScreenContextExtractor.shouldAutoAttachScreen(queryText)
                && (capturedScreen != null || capturedScreenshotJpeg != null)) {
            screenChip.setText("如需识屏，请先点此开启（已按隐私设置跳过）");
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
        if (attachScreen) {
            // 单轮授权：发送后立即复位识屏开关，防止下一轮无意继续附带截图
            includeScreen = false;
            refreshScreenChip();
        }

        busy = true;
        actionBadgeView.setVisibility(GONE);
        voice.resetStreamingSpeech();
        voice.markTurnStarted();
        setVisualState(VoiceAuraView.Mode.THINKING,
                photoBytes != null ? "正在看照片并思考…"
                        : screenshotBytes != null ? "正在看屏幕并思考…" : "正在思考…");
        replyView.setText("…");
        refreshPrimaryOrb();

        var cancelFlag = new AtomicBoolean(false);
        activeCancel.set(cancelFlag);
        final int reqSessionGen = sessionGen.get();
        final int reqIdGen = requestGen.incrementAndGet();

        if (netExecutor.isShutdown()) {
            busy = false;
            refreshPrimaryOrb();
            return;
        }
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
                    if (cancelFlag.get() || reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get()) return;
                    String type = event.optString("type", "");
                    if ("preview".equals(type)) {
                        // P1-4：工具执行前预览仅展示文字，不提前送入不可撤回的语音播报
                        String piece = event.optString("text", "");
                        streamBuf.append(piece);
                        String snapshot = streamBuf.toString();
                        main.post(() -> {
                            if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed) return;
                            replyView.setText(snapshot);
                            replyScroll.post(() -> replyScroll.fullScroll(View.FOCUS_DOWN));
                        });
                    } else if ("delta".equals(type) || "replace".equals(type)) {
                        String piece = event.optString("text", "");
                        if ("replace".equals(type)) {
                            streamBuf.setLength(0);
                        }
                        streamBuf.append(piece);
                        String snapshot = streamBuf.toString();
                        main.post(() -> {
                            if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed) return;
                            replyView.setText(snapshot);
                            replyScroll.post(() -> replyScroll.fullScroll(View.FOCUS_DOWN));
                            voice.feedStreamingReply(snapshot, false);
                        });
                    } else if ("status".equals(type)) {
                        String hint = event.optString("text", "");
                        if (!hint.isEmpty()) {
                            main.post(() -> {
                                if (reqSessionGen == sessionGen.get() && reqIdGen == requestGen.get() && !destroyed) {
                                    statusView.setText(hint);
                                }
                            });
                        }
                    } else if ("device_action".equals(type)) {
                        JSONObject actionObj = event.optJSONObject("action");
                        if (actionObj != null) {
                            handleIncomingDeviceAction(activeConnection, actionObj, reqSessionGen, reqIdGen);
                        }
                    } else if ("task_state".equals(type)) {
                        handleIncomingTaskState(activeConnection, event, reqSessionGen, reqIdGen);
                    }
                }, cancelFlag, activeConn::set);

                String finalReply = done.optString("reply", streamBuf.toString());
                String errorDetail = done.optString("error_detail", "").trim();
                String receiptStatus = done.optString("status", "").trim().toLowerCase();
                ChatSession.notifyExternalMessage();
                main.post(() -> {
                    if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed) return;
                    busy = false;
                    activePhoneTaskId = null;
                    pendingTakeoverTaskId = null;
                    AssistantWindowHost.exitMiniPillMode();
                    // 流结束时自动清理未处理的过期确认卡
                    resolveConfirm(false);
                    refreshPrimaryOrb();
                    if (!errorDetail.isEmpty() || "failed".equals(receiptStatus) || "rejected".equals(receiptStatus)) {
                        String shown = !errorDetail.isEmpty() ? errorDetail
                                : (!finalReply.isBlank() ? finalReply : "当前请求未完成，请稍后重试。");
                        replyView.setText(shown);
                        setVisualState(VoiceAuraView.Mode.IDLE, "请求未完成");
                        return;
                    }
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
                    if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed) return;
                    busy = false;
                    activePhoneTaskId = null;
                    pendingTakeoverTaskId = null;
                    AssistantWindowHost.exitMiniPillMode();
                    resolveConfirm(false);
                    setVisualState(VoiceAuraView.Mode.IDLE, "已取消");
                    refreshPrimaryOrb();
                });
            } catch (Exception err) {
                String msg = (err instanceof ChatConnection.Failure f && f.code == 401)
                        ? "设备授权已失效，请重新打开 BotHeart 配对。"
                        : "连接失败，请检查网络后重试。";
                main.post(() -> {
                    if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed) return;
                    busy = false;
                    activePhoneTaskId = null;
                    pendingTakeoverTaskId = null;
                    AssistantWindowHost.exitMiniPillMode();
                    resolveConfirm(false);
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

    private void handleIncomingTaskState(
            ChatConnection conn, JSONObject event, int reqSessionGen, int reqIdGen) {
        String taskId = event.optString("task_id", "").trim();
        String state = event.optString("state", "").trim().toLowerCase();
        String label = event.optString("summary", "").trim();
        int step = event.optInt("step", 0);
        int budget = event.optInt("budget", 0);
        main.post(() -> {
            if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed || !sessionVisible) return;
            if (!taskId.isEmpty()) {
                activePhoneTaskId = taskId;
            }
            if ("running".equals(state) || "planning".equals(state) || "reflecting".equals(state)) {
                String stepPrefix = (step > 0 && budget > 0) ? ("第 " + step + "/" + budget + " 步 · ") : "";
                String pillText = stepPrefix + (label.isEmpty() ? "心正在操作手机…" : label);
                AssistantWindowHost.enterMiniPillMode(pillText, () -> onEmergencyStopTriggered(conn));
            } else if ("takeover".equals(state)) {
                AssistantWindowHost.exitMiniPillMode();
                if (pendingConfirmRequestId != null) {
                    resolveConfirm(false);
                }
                pendingTakeoverTaskId = taskId;
                pendingConfirmRequestId = "takeover:" + taskId;
                pendingConfirmAction = null;
                pendingConfirmBoundNotice = null;
                pendingConfirmDeadlineMs = SystemClock.elapsedRealtime() + 300_000L;
                confirmSummaryView.setText("需要你接管：" + (label.isEmpty() ? "请手动完成当前验证或登录" : label)
                        + "\n完成后点「确认」继续，或点「取消」结束任务。");
                confirmCard.setVisibility(VISIBLE);
                statusView.setText("人工接管中（完成后点确认继续）");
                scheduleConfirmTimeout(pendingConfirmRequestId, 300_000L);
            } else {
                AssistantWindowHost.exitMiniPillMode();
            }
        });
    }

    private void onEmergencyStopTriggered(ChatConnection conn) {
        HeartAccessibilityService.triggerEmergencyStop();
        String tid = activePhoneTaskId;
        activePhoneTaskId = null;
        pendingTakeoverTaskId = null;
        if (conn != null && tid != null && !tid.isEmpty()) {
            var t = new Thread(() -> {
                try { conn.call("POST", "phone-task/" + tid + "/abort", new JSONObject()); } catch (Throwable ignored) {}
            }, "phone-task-abort");
            t.setDaemon(true);
            t.start();
        }
        cancelActiveRequest();
        actionBadgeView.setVisibility(VISIBLE);
        actionBadgeView.setText("⛔ 已急停并中止手机操控");
        setVisualState(VoiceAuraView.Mode.IDLE, "已急停");
        refreshPrimaryOrb();
    }

    private void handleIncomingDeviceAction(
            ChatConnection conn, JSONObject actionObj, int reqSessionGen, int reqIdGen) {
        String requestId = actionObj.optString("request_id", "");
        String actionName = actionObj.optString("action", "");
        boolean requiresConfirm = actionObj.optBoolean("requires_confirm", false);
        int expiresInSec = Math.max(1, Math.min(120, actionObj.optInt("expires_in_sec", 45)));

        if (requiresConfirm) {
            main.post(() -> {
                if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed || !sessionVisible) {
                    PhoneActionExecutor.postResultAsync(conn, requestId,
                            new PhoneActionExecutor.Result(false, "请求已取消或浮层已关闭，操作已取消。", null));
                    return;
                }
                if (isActionTerminal(requestId)) return;
                AssistantWindowHost.exitMiniPillMode();
                // R2-P0-4：使用本机实时核验快照构造确认卡片，通知消失或属敏感通知时直接拒绝弹出确认按钮
                PhoneActionExecutor.ConfirmBrief brief = PhoneActionExecutor.prepareConfirm(appContext, actionObj);
                if (!brief.valid()) {
                    markActionTerminal(requestId);
                    actionBadgeView.setVisibility(VISIBLE);
                    actionBadgeView.setText("✕ " + brief.rejectReason());
                    PhoneActionExecutor.postResultAsync(conn, requestId,
                            new PhoneActionExecutor.Result(false, brief.rejectReason(), null));
                    return;
                }
                showConfirmCardOnMain(requestId, actionObj, brief.summary(), brief.boundNotice(), expiresInSec);
            });
            return;
        }

        String summary = actionObj.optString("summary", "执行手机操作");
        boolean isUiAction = "ui_inspect".equals(actionName) || "ui_act".equals(actionName);
        if (isUiAction) {
            AssistantWindowHost.enterMiniPillMode(summary, () -> onEmergencyStopTriggered(conn));
        }
        if (actionExecutor.isShutdown()) return;
        actionExecutor.execute(() -> {
            if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed || !sessionVisible) {
                return;
            }
            main.post(() -> {
                if (reqSessionGen == sessionGen.get() && reqIdGen == requestGen.get() && !destroyed) {
                    actionBadgeView.setVisibility(VISIBLE);
                    actionBadgeView.setText("正在执行：" + summary + "…");
                }
            });
            PhoneActionExecutor.Result res = PhoneActionExecutor.execute(appContext, actionObj, false, null);
            String code = res.details() != null ? res.details().optString("code", "") : "";
            // 手机端权威安全门禁：click_index / tap_xy 命中高危或子树超限时，立即切回半屏弹真实确认卡，不直接回传失败
            if (!res.ok() && "needs_confirm".equals(code)) {
                String realSummary = res.details().optString("confirm_summary", summary);
                if (realSummary.isBlank()) realSummary = summary;
                final String finalSummary = realSummary;
                main.post(() -> {
                    if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed || !sessionVisible) {
                        PhoneActionExecutor.postResultAsync(conn, requestId, res);
                        return;
                    }
                    if (isActionTerminal(requestId)) return;
                    AssistantWindowHost.exitMiniPillMode();
                    showConfirmCardOnMain(requestId, actionObj, finalSummary, null, Math.min(45, expiresInSec));
                });
                return;
            }
            main.post(() -> {
                if (reqSessionGen != sessionGen.get() || reqIdGen != requestGen.get() || destroyed || !sessionVisible) {
                    return;
                }
                if (!markActionTerminal(requestId)) return;
                actionBadgeView.setVisibility(VISIBLE);
                actionBadgeView.setText((res.ok() ? "✓ " : "✕ ") + res.message());
                PhoneActionExecutor.postResultAsync(conn, requestId, res);
            });
        });
    }

    private void showConfirmCardOnMain(
            String requestId,
            JSONObject actionObj,
            String summary,
            HeartNotificationListener.ReplyTarget boundNotice,
            int expiresInSec) {
        if (pendingConfirmRequestId != null && !pendingConfirmRequestId.equals(requestId)) {
            resolveConfirm(false);
        }
        pendingTakeoverTaskId = null;
        pendingConfirmRequestId = requestId;
        pendingConfirmAction = actionObj;
        pendingConfirmBoundNotice = boundNotice;
        pendingConfirmDeadlineMs = SystemClock.elapsedRealtime() + expiresInSec * 1000L;
        confirmSummaryView.setText(summary);
        confirmCard.setVisibility(VISIBLE);
        statusView.setText("等待你的确认（" + expiresInSec + "s 内有效）");
        scheduleConfirmTimeout(requestId, expiresInSec * 1000L);
    }

    private void scheduleConfirmTimeout(String requestId, long delayMs) {
        if (confirmTimeoutRunnable != null) {
            main.removeCallbacks(confirmTimeoutRunnable);
        }
        confirmTimeoutRunnable = () -> {
            if (requestId != null && requestId.equals(pendingConfirmRequestId)) {
                resolveConfirm(false, "确认已超时自动取消");
            }
        };
        main.postDelayed(confirmTimeoutRunnable, delayMs);
    }

    private boolean isActionTerminal(String requestId) {
        return requestId != null && !requestId.isBlank() && terminalActionIds.contains(requestId);
    }

    private boolean markActionTerminal(String requestId) {
        if (requestId == null || requestId.isBlank()) return true;
        if (terminalActionIds.contains(requestId)) return false;
        if (terminalActionIds.size() >= 64) {
            var it = terminalActionIds.iterator();
            if (it.hasNext()) {
                it.next();
                it.remove();
            }
        }
        terminalActionIds.add(requestId);
        return true;
    }

    private void resolveConfirm(boolean approved) {
        resolveConfirm(approved, null);
    }

    private void resolveConfirm(boolean approved, String customCancelNote) {
        if (confirmTimeoutRunnable != null) {
            main.removeCallbacks(confirmTimeoutRunnable);
            confirmTimeoutRunnable = null;
        }
        String rid = pendingConfirmRequestId;
        String takeoverId = pendingTakeoverTaskId;
        JSONObject actionObj = pendingConfirmAction;
        HeartNotificationListener.ReplyTarget boundNotice = pendingConfirmBoundNotice;
        long deadline = pendingConfirmDeadlineMs;
        pendingConfirmRequestId = null;
        pendingTakeoverTaskId = null;
        pendingConfirmAction = null;
        pendingConfirmBoundNotice = null;
        pendingConfirmDeadlineMs = 0L;
        confirmCard.setVisibility(GONE);
        ChatConnection conn = this.connection;
        if (takeoverId != null && !takeoverId.isEmpty()) {
            String route = "phone-task/" + takeoverId + (approved ? "/resume" : "/abort");
            if (sessionVisible && !destroyed) {
                actionBadgeView.setVisibility(VISIBLE);
                actionBadgeView.setText(approved ? "▶ 已继续多步任务" : "✕ 已结束多步任务");
            }
            if (conn != null) {
                var t = new Thread(() -> {
                    try { conn.call("POST", route, new JSONObject()); } catch (Throwable ignored) {}
                }, "phone-task-takeover");
                t.setDaemon(true);
                t.start();
            }
            return;
        }
        if (rid == null || rid.isEmpty() || actionObj == null) return;
        if (!approved) {
            markActionTerminal(rid);
            String note = customCancelNote != null ? customCancelNote : "已取消操作";
            if (sessionVisible && !destroyed) {
                actionBadgeView.setVisibility(VISIBLE);
                actionBadgeView.setText("✕ " + note);
            }
            PhoneActionExecutor.postResultAsync(conn, rid, new PhoneActionExecutor.Result(false, "主人取消了该操作。", null));
            return;
        }
        // P0-4：超过服务端确认有效期绝不在手机上补执行
        if (deadline > 0L && SystemClock.elapsedRealtime() > deadline) {
            markActionTerminal(rid);
            actionBadgeView.setVisibility(VISIBLE);
            actionBadgeView.setText("✕ 该确认已超时失效，未执行");
            return;
        }
        if (!markActionTerminal(rid)) return;
        if (actionExecutor.isShutdown()) return;
        actionExecutor.execute(() -> {
            PhoneActionExecutor.Result res = PhoneActionExecutor.execute(appContext, actionObj, true, boundNotice);
            main.post(() -> {
                if (sessionVisible && !destroyed) {
                    actionBadgeView.setVisibility(VISIBLE);
                    actionBadgeView.setText((res.ok() ? "✓ " : "✕ ") + res.message());
                }
                PhoneActionExecutor.postResultAsync(conn, rid, res);
            });
        });
    }

    private void cancelActiveRequest() {
        // R2-P0-5：立即递增 requestGen 使所有在途与已投递主线程的旧请求回调瞬间失效
        requestGen.incrementAndGet();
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
        resolveConfirm(false);
    }

    private void toggleAutoContinue() {
        autoContinue = !autoContinue;
        AssistantStatusHelper.setAutoContinueEnabled(appContext, autoContinue);
        refreshAutoContinueButton();
        statusView.setText(autoContinue ? "已开启连续对话" : "已关闭连续对话");
    }

    private void refreshAutoContinueButton() {
        autoContinueBtn.setSelected(autoContinue);
        autoContinueBtn.setStateDescription(autoContinue ? "已开启" : "已关闭");
        if (autoContinue) {
            autoContinueBtn.setBackground(rippleOf(new InsetDrawable(
                    circleDrawable(palette.accentSoft, withAlpha(palette.accent, 90)), dp(3), dp(5), dp(3), dp(5))));
            autoContinueBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.AUTO_LOOP, palette.accent, density));
        } else {
            autoContinueBtn.setBackground(rippleOf(new InsetDrawable(
                    circleDrawable(palette.iconBtnBg, 0), dp(3), dp(5), dp(3), dp(5))));
            autoContinueBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.AUTO_LOOP, palette.textMuted, density));
        }
    }

    private void triggerCameraSnap() {
        voice.cancelListening();
        voice.stopSpeaking();
        if (PhoneActionExecutor.isDeviceLocked(appContext)) {
            host.onRequestUnlock(host::onRequestCameraSnap);
            return;
        }
        host.onRequestCameraSnap();
    }

    private void toggleMute() {
        voice.setMuted(!voice.isMuted());
        refreshMuteButton();
        statusView.setText(voice.isMuted() ? "已静音，仅文字回复" : "已开启语音播报");
    }

    private void refreshMuteButton() {
        boolean muted = voice.isMuted();
        muteBtn.setSelected(!muted);
        muteBtn.setStateDescription(muted ? "已静音" : "已开启");
        muteBtn.setBackground(rippleOf(new InsetDrawable(
                circleDrawable(palette.iconBtnBg, 0), dp(3), dp(5), dp(3), dp(5))));
        if (muted) {
            muteBtn.setImageDrawable(AssistantIcons.create(AssistantIcons.Kind.SPEAKER_OFF, palette.textMuted, density));
        } else {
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
            screenChip.setBackground(rippleOf(roundRect(palette.accentSoft, dp(14), dp(14), dp(14), dp(14), palette.accent)));
        } else {
            screenChip.setText("附带当前屏幕（" + appName + "）· 点此开启");
            screenChip.setTextColor(palette.textSecondary);
            screenChip.setBackground(rippleOf(roundRect(palette.chipBg, dp(14), dp(14), dp(14), dp(14), palette.chipBorder)));
        }
    }

    private void openFullChat() {
        if (PhoneActionExecutor.isDeviceLocked(appContext)) {
            host.onRequestUnlock(() -> {
                if (sessionVisible && !destroyed && !PhoneActionExecutor.isDeviceLocked(appContext)) {
                    openFullChat();
                }
            });
            return;
        }
        dismissOverlay();
        var intent = new Intent(appContext, ComposeActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        appContext.startActivity(intent);
        host.onRequestOpenChat();
    }

    private void dismissOverlay() {
        voice.cancelListening();
        voice.stopSpeaking();
        host.onDismissRequested();
    }

    private ImageView makeHeaderIconButton(Context ctx, AssistantIcons.Kind kind, String desc) {
        var iv = new ImageView(ctx);
        iv.setScaleType(ImageView.ScaleType.CENTER_INSIDE);
        iv.setPadding(dp(11), dp(13), dp(11), dp(13));
        iv.setBackground(rippleOf(new InsetDrawable(
                circleDrawable(palette.iconBtnBg, 0), dp(3), dp(5), dp(3), dp(5))));
        iv.setImageDrawable(AssistantIcons.create(kind, palette.textPrimary, density));
        iv.setContentDescription(desc);
        return iv;
    }

    private TextView makePillButton(Context ctx, String label, int bgColor, int textColor) {
        var btn = new TextView(ctx);
        btn.setText(label);
        btn.setTextColor(textColor);
        btn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f);
        btn.setPadding(dp(14), dp(10), dp(14), dp(10));
        btn.setBackground(rippleOf(roundRect(bgColor, dp(24), dp(24), dp(24), dp(24), 0)));
        return btn;
    }

    private Drawable rippleOf(Drawable content) {
        return new RippleDrawable(ColorStateList.valueOf(palette.rippleColor), content, null);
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

    private static final class MaxWidthLinearLayout extends LinearLayout {
        private final int maxWidthPx;

        MaxWidthLinearLayout(Context context, int maxWidthPx) {
            super(context);
            this.maxWidthPx = maxWidthPx;
        }

        @Override
        protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
            int mode = MeasureSpec.getMode(widthMeasureSpec);
            int size = MeasureSpec.getSize(widthMeasureSpec);
            if (maxWidthPx > 0 && (mode == MeasureSpec.EXACTLY || mode == MeasureSpec.AT_MOST) && size > maxWidthPx) {
                widthMeasureSpec = MeasureSpec.makeMeasureSpec(maxWidthPx, mode);
            }
            super.onMeasure(widthMeasureSpec, heightMeasureSpec);
        }
    }

    private static final class MaxHeightScrollView extends ScrollView {
        private final int maxHeightPx;

        MaxHeightScrollView(Context context, int maxHeightPx) {
            super(context);
            this.maxHeightPx = maxHeightPx;
        }

        @Override
        protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
            int parentMode = MeasureSpec.getMode(heightMeasureSpec);
            int parentSize = MeasureSpec.getSize(heightMeasureSpec);
            int limit = maxHeightPx;
            if ((parentMode == MeasureSpec.AT_MOST || parentMode == MeasureSpec.EXACTLY) && parentSize > 0) {
                limit = Math.min(limit, parentSize);
            }
            super.onMeasure(widthMeasureSpec, MeasureSpec.makeMeasureSpec(limit, MeasureSpec.AT_MOST));
        }
    }
}
