package org.botheart.companion;

import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.Looper;
import android.text.TextUtils;
import android.util.Base64;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.FrameLayout;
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
 * 「心」系统语音与识屏半屏浮层视图。
 * 同时复用于 VoiceInteractionSession（系统默认助理长按电源键/滑角唤起）与 HeartAssistantActivity（快捷磁贴/测试入口）。
 */
public final class AssistantOverlayView extends FrameLayout {
    public interface HostCallbacks {
        void onDismissRequested();
        default void onRequestOpenChat() {}
        default void onRequestCameraSnap() {}
    }

    private static final int COLOR_SCRIM = Color.argb(148, 8, 10, 16);
    private static final int COLOR_SHEET = Color.rgb(20, 23, 31);
    private static final int COLOR_SURFACE = Color.rgb(31, 36, 48);
    private static final int COLOR_ACCENT = Color.rgb(232, 106, 134);
    private static final int COLOR_ACCENT_SOFT = Color.argb(46, 232, 106, 134);
    private static final int COLOR_OK = Color.rgb(74, 201, 140);
    private static final int COLOR_WARN_BG = Color.rgb(52, 34, 38);
    private static final int COLOR_TEXT_PRIMARY = Color.rgb(245, 247, 252);
    private static final int COLOR_TEXT_MUTED = Color.rgb(162, 170, 188);
    private static final int COLOR_BORDER = Color.argb(42, 255, 255, 255);

    private final Context appContext;
    private final HostCallbacks host;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService netExecutor = Executors.newSingleThreadExecutor();
    private final AssistantVoiceController voice;
    private final AtomicReference<AtomicBoolean> activeCancel = new AtomicReference<>(null);
    private final AtomicReference<HttpsURLConnection> activeConn = new AtomicReference<>(null);

    private final LinearLayout sheet;
    private final TextView statusView;
    private final LinearLayout waveRow;
    private final View[] waveBars = new View[5];
    private final TextView autoContinueBtn;
    private final TextView muteBtn;
    private final TextView screenChip;
    private final TextView photoChip;
    private final TextView userTranscriptView;
    private final TextView actionBadgeView;
    private final TextView replyView;
    private final ScrollView replyScroll;
    private final LinearLayout confirmCard;
    private final TextView confirmSummaryView;
    private final TextView confirmOkBtn;
    private final TextView confirmCancelBtn;
    private final EditText inputField;
    private final TextView micBtn;
    private final TextView sendBtn;

    private ChatConnection connection;
    private ScreenContextExtractor.ExtractedScreen capturedScreen;
    private byte[] capturedScreenshotJpeg;
    private byte[] capturedPhotoJpeg;
    private boolean includeScreen = false;
    private boolean autoContinue;
    private boolean sessionVisible = false;
    private boolean busy = false;
    private String pendingConfirmRequestId;
    private JSONObject pendingConfirmAction;

    public AssistantOverlayView(Context context, HostCallbacks host) {
        super(context);
        this.appContext = context.getApplicationContext();
        this.host = host;

        setBackgroundColor(COLOR_SCRIM);
        setClickable(true);
        setFocusable(true);
        setOnClickListener(v -> dismissOverlay());

        sheet = new LinearLayout(context);
        sheet.setOrientation(LinearLayout.VERTICAL);
        sheet.setBackground(roundRect(COLOR_SHEET, dp(24), dp(24), 0, 0, COLOR_BORDER));
        sheet.setPadding(dp(20), dp(14), dp(20), dp(18));
        sheet.setClickable(true);

        var sheetParams = new LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        sheetParams.gravity = Gravity.BOTTOM;
        addView(sheet, sheetParams);

        setOnApplyWindowInsetsListener((v, insets) -> {
            int navBottom = insets.getInsets(WindowInsets.Type.navigationBars()).bottom;
            int imeBottom = insets.getInsets(WindowInsets.Type.ime()).bottom;
            int bottomPad = Math.max(navBottom, imeBottom) + dp(18);
            sheet.setPadding(dp(20), dp(14), dp(20), bottomPad);
            return insets;
        });

        // 顶部拖拽指示条
        var handle = new View(context);
        handle.setBackground(roundRect(Color.argb(80, 255, 255, 255), dp(3), dp(3), dp(3), dp(3), 0));
        var handleLp = new LinearLayout.LayoutParams(dp(40), dp(4));
        handleLp.gravity = Gravity.CENTER_HORIZONTAL;
        handleLp.bottomMargin = dp(12);
        sheet.addView(handle, handleLp);

        // 顶栏：标题 + 状态 + 播报开关 + 关闭
        var header = new LinearLayout(context);
        header.setOrientation(LinearLayout.HORIZONTAL);
        header.setGravity(Gravity.CENTER_VERTICAL);
        sheet.addView(header, lpMatchWrap(0, 0, 0, dp(10)));

        var titleCol = new LinearLayout(context);
        titleCol.setOrientation(LinearLayout.VERTICAL);
        var titleColLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        header.addView(titleCol, titleColLp);

        var titleView = new TextView(context);
        titleView.setText("心 · 语音助理");
        titleView.setTextColor(COLOR_TEXT_PRIMARY);
        titleView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 17);
        titleView.setTypeface(Typeface.DEFAULT_BOLD);
        titleCol.addView(titleView);

        var statusLine = new LinearLayout(context);
        statusLine.setOrientation(LinearLayout.HORIZONTAL);
        statusLine.setGravity(Gravity.CENTER_VERTICAL);
        titleCol.addView(statusLine);

        statusView = new TextView(context);
        statusView.setText("随时听你说");
        statusView.setTextColor(COLOR_TEXT_MUTED);
        statusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        statusView.setSingleLine(true);
        statusView.setEllipsize(TextUtils.TruncateAt.END);
        statusLine.addView(statusView, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // 实时 5 柱收音声波条（收音时可见跳动，直观看清麦克风是否已捕获声音）
        waveRow = new LinearLayout(context);
        waveRow.setOrientation(LinearLayout.HORIZONTAL);
        waveRow.setGravity(Gravity.CENTER_VERTICAL);
        waveRow.setVisibility(GONE);
        var waveLp = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(16));
        waveLp.leftMargin = dp(8);
        statusLine.addView(waveRow, waveLp);
        for (int i = 0; i < waveBars.length; i++) {
            var bar = new View(context);
            bar.setBackground(roundRect(COLOR_ACCENT, dp(2), dp(2), dp(2), dp(2), 0));
            var blp = new LinearLayout.LayoutParams(dp(3), dp(4));
            if (i > 0) blp.leftMargin = dp(2);
            waveRow.addView(bar, blp);
            waveBars[i] = bar;
        }

        autoContinue = AssistantStatusHelper.isAutoContinueEnabled(appContext);
        autoContinueBtn = makePillButton(context, autoContinue ? "连聊开" : "连聊关", COLOR_SURFACE,
                autoContinue ? COLOR_TEXT_PRIMARY : COLOR_TEXT_MUTED);
        autoContinueBtn.setOnClickListener(v -> toggleAutoContinue());
        header.addView(autoContinueBtn, lpWrap(dp(6), 0, 0, 0));

        muteBtn = makePillButton(context, "播报开", COLOR_SURFACE, COLOR_TEXT_PRIMARY);
        muteBtn.setOnClickListener(v -> toggleMute());
        header.addView(muteBtn, lpWrap(dp(6), 0, 0, 0));

        var openAppBtn = makePillButton(context, "进对话", COLOR_SURFACE, COLOR_TEXT_PRIMARY);
        openAppBtn.setOnClickListener(v -> openFullChat());
        header.addView(openAppBtn, lpWrap(dp(6), 0, 0, 0));

        var closeBtn = makePillButton(context, "收起", COLOR_SURFACE, COLOR_TEXT_MUTED);
        closeBtn.setOnClickListener(v -> dismissOverlay());
        header.addView(closeBtn, lpWrap(dp(6), 0, 0, 0));

        // 屏幕上下文开关条（默认隐藏，捕获到当前屏内容时显示，隐私优先默认关闭）
        screenChip = new TextView(context);
        screenChip.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        screenChip.setPadding(dp(12), dp(7), dp(12), dp(7));
        screenChip.setSingleLine(true);
        screenChip.setEllipsize(TextUtils.TruncateAt.END);
        screenChip.setVisibility(GONE);
        screenChip.setOnClickListener(v -> {
            includeScreen = !includeScreen;
            refreshScreenChip();
        });
        sheet.addView(screenChip, lpWrap(0, 0, 0, dp(10)));

        // P2 实拍照片附带条（拍完照后自动亮起，点此可移除）
        photoChip = new TextView(context);
        photoChip.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        photoChip.setPadding(dp(12), dp(7), dp(12), dp(7));
        photoChip.setTextColor(COLOR_ACCENT);
        photoChip.setBackground(roundRect(COLOR_ACCENT_SOFT, dp(14), dp(14), dp(14), dp(14), COLOR_ACCENT));
        photoChip.setVisibility(GONE);
        photoChip.setOnClickListener(v -> {
            capturedPhotoJpeg = null;
            photoChip.setVisibility(GONE);
        });
        sheet.addView(photoChip, lpWrap(0, 0, 0, dp(10)));

        // 用户实时转写气泡
        userTranscriptView = new TextView(context);
        userTranscriptView.setTextColor(Color.rgb(224, 229, 240));
        userTranscriptView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        userTranscriptView.setPadding(dp(12), dp(9), dp(12), dp(9));
        userTranscriptView.setBackground(roundRect(COLOR_SURFACE, dp(14), dp(14), dp(14), dp(14), COLOR_BORDER));
        userTranscriptView.setVisibility(GONE);
        sheet.addView(userTranscriptView, lpMatchWrap(0, 0, 0, dp(8)));

        // 动作执行回执徽章
        actionBadgeView = new TextView(context);
        actionBadgeView.setTextColor(COLOR_OK);
        actionBadgeView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        actionBadgeView.setPadding(dp(10), dp(6), dp(10), dp(6));
        actionBadgeView.setBackground(roundRect(Color.argb(38, 74, 201, 140), dp(10), dp(10), dp(10), dp(10), 0));
        actionBadgeView.setVisibility(GONE);
        sheet.addView(actionBadgeView, lpMatchWrap(0, 0, 0, dp(8)));

        // 高风险动作二次确认卡（拨号/短信草稿）
        confirmCard = new LinearLayout(context);
        confirmCard.setOrientation(LinearLayout.VERTICAL);
        confirmCard.setBackground(roundRect(COLOR_WARN_BG, dp(14), dp(14), dp(14), dp(14), COLOR_ACCENT));
        confirmCard.setPadding(dp(14), dp(12), dp(14), dp(12));
        confirmCard.setVisibility(GONE);
        sheet.addView(confirmCard, lpMatchWrap(0, 0, 0, dp(10)));

        var confirmTitle = new TextView(context);
        confirmTitle.setText("需要你的确认");
        confirmTitle.setTextColor(COLOR_ACCENT);
        confirmTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        confirmTitle.setTypeface(Typeface.DEFAULT_BOLD);
        confirmCard.addView(confirmTitle);

        confirmSummaryView = new TextView(context);
        confirmSummaryView.setTextColor(COLOR_TEXT_PRIMARY);
        confirmSummaryView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        confirmCard.addView(confirmSummaryView, lpMatchWrap(0, dp(4), 0, dp(10)));

        var confirmBtns = new LinearLayout(context);
        confirmBtns.setOrientation(LinearLayout.HORIZONTAL);
        confirmCard.addView(confirmBtns, lpMatchWrap(0, 0, 0, 0));

        confirmOkBtn = makePillButton(context, "确认执行", COLOR_ACCENT, Color.WHITE);
        confirmOkBtn.setGravity(Gravity.CENTER);
        confirmOkBtn.setOnClickListener(v -> resolveConfirm(true));
        confirmBtns.addView(confirmOkBtn, new LinearLayout.LayoutParams(0, dp(40), 1f));

        confirmCancelBtn = makePillButton(context, "取消", COLOR_SURFACE, COLOR_TEXT_MUTED);
        confirmCancelBtn.setGravity(Gravity.CENTER);
        confirmCancelBtn.setOnClickListener(v -> resolveConfirm(false));
        var cancelLp = new LinearLayout.LayoutParams(0, dp(40), 1f);
        cancelLp.leftMargin = dp(8);
        confirmBtns.addView(confirmCancelBtn, cancelLp);

        // 「心」回复展示区（限高可滚动）
        replyScroll = new ScrollView(context);
        var replyLp = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        replyLp.bottomMargin = dp(12);
        sheet.addView(replyScroll, replyLp);

        replyView = new TextView(context);
        replyView.setText("我在呢，直接说话或者打字就好。");
        replyView.setTextColor(COLOR_TEXT_PRIMARY);
        replyView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        replyView.setLineSpacing(dp(3), 1.12f);
        replyView.setMaxLines(14);
        replyView.setPadding(dp(2), dp(4), dp(2), dp(4));
        replyScroll.addView(replyView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // 底部输入与麦克风栏
        var bottomBar = new LinearLayout(context);
        bottomBar.setOrientation(LinearLayout.HORIZONTAL);
        bottomBar.setGravity(Gravity.CENTER_VERTICAL);
        sheet.addView(bottomBar, lpMatchWrap(0, dp(2), 0, 0));

        var snapBtn = makePillButton(context, "拍图", COLOR_SURFACE, COLOR_TEXT_PRIMARY);
        snapBtn.setMinHeight(dp(44));
        snapBtn.setGravity(Gravity.CENTER);
        snapBtn.setOnClickListener(v -> triggerCameraSnap());
        bottomBar.addView(snapBtn, lpWrap(0, 0, dp(8), 0));

        inputField = new EditText(context);
        inputField.setHint("说点什么，或让我定闹钟/开应用…");
        inputField.setHintTextColor(COLOR_TEXT_MUTED);
        inputField.setTextColor(COLOR_TEXT_PRIMARY);
        inputField.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        inputField.setSingleLine(true);
        inputField.setImeOptions(EditorInfo.IME_ACTION_SEND);
        inputField.setBackground(roundRect(COLOR_SURFACE, dp(22), dp(22), dp(22), dp(22), COLOR_BORDER));
        inputField.setPadding(dp(14), dp(10), dp(14), dp(10));
        inputField.setMinHeight(dp(44));
        inputField.setOnEditorActionListener((tv, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_SEND) {
                submitInputField();
                return true;
            }
            return false;
        });
        var inputLp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        bottomBar.addView(inputField, inputLp);

        sendBtn = makePillButton(context, "发送", COLOR_SURFACE, COLOR_TEXT_PRIMARY);
        sendBtn.setMinHeight(dp(44));
        sendBtn.setGravity(Gravity.CENTER);
        sendBtn.setOnClickListener(v -> submitInputField());
        bottomBar.addView(sendBtn, lpWrap(dp(8), 0, 0, 0));

        micBtn = makePillButton(context, "说话", COLOR_ACCENT, Color.WHITE);
        micBtn.setMinHeight(dp(44));
        micBtn.setMinWidth(dp(64));
        micBtn.setGravity(Gravity.CENTER);
        micBtn.setTypeface(Typeface.DEFAULT_BOLD);
        micBtn.setOnClickListener(v -> toggleVoiceInput());
        bottomBar.addView(micBtn, lpWrap(dp(8), 0, 0, 0));

        voice = new AssistantVoiceController(appContext, new AssistantVoiceController.Listener() {
            @Override
            public void onListeningStateChanged(boolean listening, String statusHint) {
                waveRow.setVisibility(listening ? VISIBLE : GONE);
                if (listening) {
                    micBtn.setText("停听");
                    micBtn.setBackground(roundRect(Color.rgb(214, 62, 92), dp(22), dp(22), dp(22), dp(22), 0));
                    if (!statusHint.isEmpty()) statusView.setText(statusHint);
                } else {
                    updateWaveBars(0f);
                    micBtn.setText("说话");
                    micBtn.setBackground(roundRect(COLOR_ACCENT, dp(22), dp(22), dp(22), dp(22), 0));
                    if (!busy && !statusHint.isEmpty()) statusView.setText(statusHint);
                }
            }

            @Override
            public void onRmsLevel(float level) {
                updateWaveBars(level);
            }

            @Override
            public void onPartialTranscript(String text) {
                userTranscriptView.setVisibility(VISIBLE);
                userTranscriptView.setText("“" + text + "”");
            }

            @Override
            public void onFinalTranscript(String text) {
                userTranscriptView.setVisibility(VISIBLE);
                userTranscriptView.setText(text);
                sendQuery(text);
            }

            @Override
            public void onRecognitionError(String message) {
                statusView.setText(message);
            }

            @Override
            public void onSpeakingChanged(boolean speaking) {
                if (speaking && !busy) {
                    statusView.setText("心正在说话… 点「说话」可打断");
                } else if (!busy && !voice.isListening()) {
                    statusView.setText("随时听你说");
                }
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
        refreshMuteButton();
    }

    public void onSessionShown(boolean autoListen) {
        sessionVisible = true;
        WakeWordService.setMicYielded(true);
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
                photoChip.setText("✓ 已附带实拍照片（" + Math.max(1, jpegBytes.length / 1024) + " KB）· 点此移除");
                photoChip.setVisibility(VISIBLE);
                statusView.setText("照片已就绪，直接说话问「心」吧");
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
                        replyView.setText("这台手机还没有配对 BotHeart，先点右上角「进对话」完成配对吧。");
                    });
                }
            } catch (Exception e) {
                main.post(() -> statusView.setText("暂时无法读取设备凭据"));
            }
        });
    }

    private void toggleVoiceInput() {
        if (busy) {
            cancelActiveRequest();
            voice.stopSpeaking();
            statusView.setText("已停止当前回复");
            return;
        }
        if (voice.isListening()) {
            voice.stopListening();
        } else {
            voice.startListening();
        }
    }

    private void submitInputField() {
        String text = inputField.getText() == null ? "" : inputField.getText().toString().trim();
        if (text.isEmpty() || busy) return;
        inputField.setText("");
        userTranscriptView.setVisibility(VISIBLE);
        userTranscriptView.setText(text);
        sendQuery(text);
    }

    private void sendQuery(String queryText) {
        if (queryText == null || queryText.isBlank()) return;
        if (busy) cancelActiveRequest();

        // 毫秒级本机直通快路径（仅匹配完全无歧义的纯硬件/媒体/电量短指令，断网/电梯内也秒响应）
        if (capturedPhotoJpeg == null && !includeScreen) {
            LocalFastCommandRouter.Match fast = LocalFastCommandRouter.tryMatch(queryText);
            if (fast != null) {
                PhoneActionExecutor.Result res = PhoneActionExecutor.execute(appContext, fast.actionPayload(), false);
                actionBadgeView.setVisibility(VISIBLE);
                actionBadgeView.setText((res.ok() ? "⚡ " : "✕ ") + res.message());
                replyView.setText(res.message());
                statusView.setText("本机极速执行完成");
                voice.resetStreamingSpeech();
                voice.feedStreamingReply(res.message(), true);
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
            statusView.setText("尚未配对");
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
        statusView.setText(photoBytes != null ? "正在看照片并思考…"
                : screenshotBytes != null ? "正在看屏幕并思考…" : "心正在思考…");
        replyView.setText("…");
        micBtn.setText("停止");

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
                    micBtn.setText("说话");
                    statusView.setText("已完成 · 点「说话」可继续聊");
                    if (!finalReply.isBlank()) {
                        replyView.setText(finalReply);
                        voice.feedStreamingReply(finalReply, true);
                    }
                });
            } catch (ChatConnection.StreamCancelled | ChatConnection.StreamCancelledBeforeSend ignored) {
                main.post(() -> {
                    busy = false;
                    micBtn.setText("说话");
                    statusView.setText("已取消");
                });
            } catch (Exception err) {
                String msg = (err instanceof ChatConnection.Failure f && f.code == 401)
                        ? "设备授权已失效，请重新打开 BotHeart 配对。"
                        : "连接「心」失败，请检查网络后重试。";
                main.post(() -> {
                    busy = false;
                    micBtn.setText("说话");
                    statusView.setText("请求失败");
                    replyView.setText(msg);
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
        // 在主线程/系统上下文执行 Intent 并立即异步回传结果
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
        autoContinueBtn.setText(autoContinue ? "连聊开" : "连聊关");
        autoContinueBtn.setTextColor(autoContinue ? COLOR_TEXT_PRIMARY : COLOR_TEXT_MUTED);
    }

    private void updateWaveBars(float level) {
        float clamped = Math.max(0f, Math.min(1f, level));
        float[] weights = new float[]{0.55f, 0.85f, 1.0f, 0.80f, 0.50f};
        for (int i = 0; i < waveBars.length; i++) {
            int h = dp(4) + Math.round(dp(12) * clamped * weights[i]);
            var lp = waveBars[i].getLayoutParams();
            if (lp != null && lp.height != h) {
                lp.height = h;
                waveBars[i].setLayoutParams(lp);
            }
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
    }

    private void refreshMuteButton() {
        boolean muted = voice.isMuted();
        muteBtn.setText(muted ? "已静音" : "播报开");
        muteBtn.setTextColor(muted ? COLOR_TEXT_MUTED : COLOR_TEXT_PRIMARY);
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
            screenChip.setText("✓ 将附带当前屏幕（" + appName + (hasShot ? " · 含截图" : "") + "）");
            screenChip.setTextColor(COLOR_ACCENT);
            screenChip.setBackground(roundRect(COLOR_ACCENT_SOFT, dp(14), dp(14), dp(14), dp(14), COLOR_ACCENT));
        } else {
            screenChip.setText("＋ 附带当前屏幕（" + appName + "）· 点此开启");
            screenChip.setTextColor(COLOR_TEXT_MUTED);
            screenChip.setBackground(roundRect(COLOR_SURFACE, dp(14), dp(14), dp(14), dp(14), COLOR_BORDER));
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

    private TextView makePillButton(Context ctx, String label, int bgColor, int textColor) {
        var btn = new TextView(ctx);
        btn.setText(label);
        btn.setTextColor(textColor);
        btn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        btn.setPadding(dp(12), dp(8), dp(12), dp(8));
        btn.setBackground(roundRect(bgColor, dp(18), dp(18), dp(18), dp(18), COLOR_BORDER));
        return btn;
    }

    private GradientDrawable roundRect(int fill, float tl, float tr, float br, float bl, int stroke) {
        var d = new GradientDrawable();
        d.setColor(fill);
        d.setCornerRadii(new float[]{tl, tl, tr, tr, br, br, bl, bl});
        if (stroke != 0) d.setStroke(dp(1), stroke);
        return d;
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

    private int dp(int value) {
        return Math.round(TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP, value, getResources().getDisplayMetrics()));
    }
}
