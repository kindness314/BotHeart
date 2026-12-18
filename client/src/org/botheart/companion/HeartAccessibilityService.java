package org.botheart.companion;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.GestureDescription;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.Path;
import android.graphics.Rect;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Settings;
import android.util.DisplayMetrics;
import android.view.Display;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * 受控无障碍服务（Phone Agent v2）：
 * 1. 输出带索引（#1..#N）、归一化坐标 [0..1000]、紧凑 flags 与稳定 state_hash 的控件树，并缓存单帧快照防错点。
 * 2. 支持 click_index / tap_xy / long_press / swipe / input_and_submit / wait_ms / recents 与旧版原语。
 * 3. 安全硬门禁（本机权威、fail-closed）：
 *    - 敏感金融/支付/密码/系统授权包严禁读树、严禁截图、严禁点击/输入；
 *    - 密码框只输出 [已隐藏]，不读取内容；
 *    - click_index 与 tap_xy 均先解析真实目标节点整棵子树做风险核验，超限/无法命中/高危一律返回 code=needs_confirm 交由主人确认卡放行；
 *    - 急停标志（triggerEmergencyStop）本地即刻中断一切等待与后续操作。
 */
public final class HeartAccessibilityService extends AccessibilityService {
    private static final AtomicReference<HeartAccessibilityService> INSTANCE = new AtomicReference<>(null);
    private static final AtomicBoolean EMERGENCY_ABORTED = new AtomicBoolean(false);
    private static final AtomicLong LAST_CONTENT_EVENT_MS = new AtomicLong(0L);
    private static final AtomicLong SNAPSHOT_SEQ = new AtomicLong(0L);
    private static final AtomicLong LAST_SCREENSHOT_ELAPSED_MS = new AtomicLong(0L);
    private static final Object SNAPSHOT_LOCK = new Object();
    private static volatile SnapshotFrame cachedSnapshot = null;

    private static final int MAX_WALK_DEPTH = 28;
    private static final int MAX_WALK_VISITS = 800;
    private static final long SNAPSHOT_TTL_MS = 8_000L;
    private static final int MAX_BOUNDS_DRIFT_NORM = 50; // 5% of normalized 1000
    private static final long GESTURE_TIMEOUT_MS = 2_000L;
    private static final long MIN_SCREENSHOT_INTERVAL_MS = 1_050L;

    private static final String[] HIGH_RISK_KEYWORDS = {
            "支付", "付款", "转账", "确认支付", "立即支付", "发红包", "下单", "提交订单", "立即购买",
            "购买", "结账", "结算", "买单", "打款", "汇款", "提现", "充值",
            "删除", "清空", "注销", "卸载", "重置", "格式化", "恢复出厂", "退出登录",
            "发送", "发布", "回复", "提交", "拨打", "确认", "确定", "同意", "允许", "授权",
            "pay", "transfer", "checkout", "purchase", "buy", "order", "submit", "confirm",
            "allow", "grant", "approve", "delete", "remove", "erase", "wipe", "reset",
            "uninstall", "send", "post"
    };

    public record SnapshotNode(
            int index,
            int[] boundsNorm,
            Rect boundsPx,
            String cls,
            String text,
            String desc,
            String viewId,
            boolean clickable,
            boolean editable,
            boolean sensitiveField) {}

    private static final class SnapshotFrame {
        final long snapshotId;
        final String pkg;
        final long capturedElapsedMs;
        final int screenW;
        final int screenH;
        final String stateHash;
        final List<SnapshotNode> nodes;
        final List<AccessibilityNodeInfo> nodeRefs;

        SnapshotFrame(
                long snapshotId,
                String pkg,
                long capturedElapsedMs,
                int screenW,
                int screenH,
                String stateHash,
                List<SnapshotNode> nodes,
                List<AccessibilityNodeInfo> nodeRefs) {
            this.snapshotId = snapshotId;
            this.pkg = pkg;
            this.capturedElapsedMs = capturedElapsedMs;
            this.screenW = screenW;
            this.screenH = screenH;
            this.stateHash = stateHash;
            this.nodes = nodes;
            this.nodeRefs = nodeRefs;
        }

        void recycleAll() {
            if (nodeRefs == null) return;
            for (AccessibilityNodeInfo ref : nodeRefs) {
                if (ref != null) {
                    try { ref.recycle(); } catch (Throwable ignored) {}
                }
            }
            nodeRefs.clear();
        }
    }

    @Override
    protected void onServiceConnected() {
        super.onServiceConnected();
        INSTANCE.set(this);
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        // 仅记录窗口变动时间戳用于操作后 wait_settled，绝不在后台读取或记录屏幕内容
        if (event != null) {
            int type = event.getEventType();
            if (type == AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED
                    || type == AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) {
                LAST_CONTENT_EVENT_MS.set(SystemClock.elapsedRealtime());
            }
        }
    }

    @Override
    public void onInterrupt() {}

    @Override
    public boolean onUnbind(Intent intent) {
        clearSnapshotCache();
        INSTANCE.compareAndSet(this, null);
        return super.onUnbind(intent);
    }

    @Override
    public void onDestroy() {
        clearSnapshotCache();
        INSTANCE.compareAndSet(this, null);
        super.onDestroy();
    }

    public static boolean isConnected() {
        return INSTANCE.get() != null;
    }

    /** 本地急停：立即中断当前等待与后续全部无障碍操作，并清空节点缓存（不等待网络）。 */
    public static void triggerEmergencyStop() {
        EMERGENCY_ABORTED.set(true);
        clearSnapshotCache();
    }

    public static void clearEmergencyStop() {
        EMERGENCY_ABORTED.set(false);
    }

    public static boolean isEmergencyAborted() {
        return EMERGENCY_ABORTED.get();
    }

    public static void clearSnapshotCache() {
        synchronized (SNAPSHOT_LOCK) {
            SnapshotFrame old = cachedSnapshot;
            cachedSnapshot = null;
            if (old != null) old.recycleAll();
        }
    }

    public static void openSettings(Context context) {
        Intent[] candidates = new Intent[]{
                new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS),
                new Intent(Settings.ACTION_SETTINGS),
        };
        for (Intent intent : candidates) {
            try {
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                context.startActivity(intent);
                return;
            } catch (Exception ignored) {
            }
        }
    }

    static boolean isHighRiskLabel(String text) {
        if (text == null || text.isBlank()) return false;
        String lower = text.toLowerCase(Locale.ROOT);
        for (String kw : HIGH_RISK_KEYWORDS) {
            if (lower.contains(kw)) return true;
        }
        return false;
    }

    /** 获取目标前台应用窗口（自动跳过 BotHeart 自身悬浮窗/迷你胶囊，避免误读或点到自己的急停按钮）。 */
    private AccessibilityNodeInfo getTargetWindowRoot() {
        String selfPkg = getPackageName();
        AccessibilityNodeInfo active = getRootInActiveWindow();
        if (active != null) {
            String pkg = active.getPackageName() == null ? "" : active.getPackageName().toString();
            if (!selfPkg.equals(pkg)) {
                return active;
            }
            active.recycle();
        }
        try {
            List<AccessibilityWindowInfo> windows = getWindows();
            if (windows != null) {
                AccessibilityNodeInfo fallback = null;
                for (AccessibilityWindowInfo win : windows) {
                    if (win == null) continue;
                    int type = win.getType();
                    if (type != AccessibilityWindowInfo.TYPE_APPLICATION) continue;
                    AccessibilityNodeInfo root = win.getRoot();
                    if (root == null) continue;
                    String pkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
                    if (selfPkg.equals(pkg)) {
                        root.recycle();
                        continue;
                    }
                    if (win.isFocused() || win.isActive()) {
                        if (fallback != null) fallback.recycle();
                        return root;
                    }
                    if (fallback == null) {
                        fallback = root;
                    } else {
                        root.recycle();
                    }
                }
                if (fallback != null) return fallback;
            }
        } catch (Throwable ignored) {
        }
        return null;
    }

    private int[] getScreenSize() {
        DisplayMetrics dm = getResources().getDisplayMetrics();
        int w = dm != null && dm.widthPixels > 0 ? dm.widthPixels : 1080;
        int h = dm != null && dm.heightPixels > 0 ? dm.heightPixels : 2400;
        return new int[]{w, h};
    }

    public static PhoneActionExecutor.Result inspectScreen(int maxNodes) {
        return inspectScreen(maxNodes, false);
    }

    public static PhoneActionExecutor.Result inspectScreen(int maxNodes, boolean includeVision) {
        if (EMERGENCY_ABORTED.get()) {
            return new PhoneActionExecutor.Result(false, "已触发急停，操作已中止。", detailWithCode("emergency_aborted"));
        }
        HeartAccessibilityService svc = INSTANCE.get();
        if (svc == null) {
            return new PhoneActionExecutor.Result(
                    false,
                    "无障碍服务未开启。如需跨 App 精准操作，请在「连接设置 → 跨 App 精准操作」中手动开启。",
                    detailWithCode("service_disconnected"));
        }
        AccessibilityNodeInfo root = svc.getTargetWindowRoot();
        if (root == null) {
            return new PhoneActionExecutor.Result(false, "当前未能获取前台窗口节点。", detailWithCode("no_window"));
        }
        try {
            int cap = Math.max(1, Math.min(80, maxNodes));
            String pkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            if (ScreenContextExtractor.isSensitivePackage(pkg)) {
                clearSnapshotCache();
                var blocked = new JSONObject()
                        .put("package", pkg)
                        .put("blocked_reason", "sensitive_package")
                        .put("count", 0)
                        .put("nodes_json", "[]");
                return new PhoneActionExecutor.Result(
                        false,
                        "安全拦截：当前处于支付/银行/密码或系统授权页面，不读取其界面控件。",
                        blocked);
            }
            int[] screen = svc.getScreenSize();
            int screenW = screen[0];
            int screenH = screen[1];

            var nodesJson = new JSONArray();
            var snapshotNodes = new ArrayList<SnapshotNode>();
            var nodeRefs = new ArrayList<AccessibilityNodeInfo>();
            var sigs = new ArrayList<UiSnapshotMath.NodeSig>();
            int[] visited = new int[]{0};
            boolean[] truncated = new boolean[]{false};

            svc.walkCollectV2(root, 0, visited, cap, screenW, screenH, nodesJson, snapshotNodes, nodeRefs, sigs, truncated);

            String stateHash = UiSnapshotMath.computeStateHash(pkg, sigs);
            long snapshotId = System.currentTimeMillis() * 100L + (SNAPSHOT_SEQ.incrementAndGet() % 100L);
            SnapshotFrame frame = new SnapshotFrame(
                    snapshotId, pkg, SystemClock.elapsedRealtime(), screenW, screenH, stateHash, snapshotNodes, nodeRefs);
            synchronized (SNAPSHOT_LOCK) {
                SnapshotFrame old = cachedSnapshot;
                cachedSnapshot = frame;
                if (old != null) old.recycleAll();
            }

            var details = new JSONObject()
                    .put("snapshot_id", snapshotId)
                    .put("package", pkg)
                    .put("screen_w", screenW)
                    .put("screen_h", screenH)
                    .put("state_hash", stateHash)
                    .put("count", nodesJson.length())
                    .put("truncated", truncated[0])
                    .put("blocked_reason", "")
                    .put("nodes_json", nodesJson.toString());

            // Phase 2 按需视觉 SoM：仅在显式请求或有效节点极少时尝试，且严禁敏感包
            if (includeVision) {
                String somB64 = svc.captureSomBase64Locked(pkg, snapshotNodes, screenW, screenH);
                if (somB64 != null && !somB64.isEmpty()) {
                    details.put("som_image_b64", somB64);
                }
            }

            return new PhoneActionExecutor.Result(
                    true,
                    "已读取当前页面（" + (pkg.isEmpty() ? "未知应用" : pkg) + "）" + nodesJson.length() + " 个可见控件。",
                    details);
        } catch (Exception err) {
            return new PhoneActionExecutor.Result(false, "页面探查失败：" + err.getMessage(), null);
        } finally {
            root.recycle();
        }
    }

    private void walkCollectV2(
            AccessibilityNodeInfo node,
            int depth,
            int[] visited,
            int cap,
            int screenW,
            int screenH,
            JSONArray outJson,
            List<SnapshotNode> outNodes,
            List<AccessibilityNodeInfo> outRefs,
            List<UiSnapshotMath.NodeSig> outSigs,
            boolean[] truncated) throws Exception {
        if (node == null || depth > MAX_WALK_DEPTH || visited[0] >= MAX_WALK_VISITS) return;
        if (outJson.length() >= cap) {
            truncated[0] = true;
            return;
        }
        visited[0]++;
        if (!node.isVisibleToUser()) return;

        Rect boundsPx = new Rect();
        node.getBoundsInScreen(boundsPx);
        boolean validBounds = boundsPx.width() > 0 && boundsPx.height() > 0
                && boundsPx.right > 0 && boundsPx.bottom > 0
                && boundsPx.left < screenW && boundsPx.top < screenH;

        boolean sensitiveField = isSensitiveAccessibilityNode(node);
        String cls = shortClassName(node.getClassName());
        String rawId = node.getViewIdResourceName() == null ? "" : node.getViewIdResourceName();
        int slash = rawId.indexOf('/');
        String shortId = slash >= 0 ? rawId.substring(slash + 1) : rawId;

        if (sensitiveField) {
            if (validBounds) {
                int idx = outNodes.size() + 1;
                int[] norm = UiSnapshotMath.toNormalizedBounds(
                        boundsPx.left, boundsPx.top, boundsPx.right, boundsPx.bottom, screenW, screenH);
                var item = new JSONObject()
                        .put("i", idx)
                        .put("cls", cls.isEmpty() ? "EditText" : cls)
                        .put("text", "[已隐藏]")
                        .put("b", new JSONArray(norm))
                        .put("flags", "e");
                outJson.put(item);
                outNodes.add(new SnapshotNode(idx, norm, new Rect(boundsPx), cls, "[已隐藏]", "", shortId, false, true, true));
                outRefs.add(AccessibilityNodeInfo.obtain(node));
                outSigs.add(new UiSnapshotMath.NodeSig(cls, "[已隐藏]", "", norm[0], norm[1], norm[2], norm[3]));
            }
            return;
        }

        String text = node.getText() == null ? "" : node.getText().toString().replaceAll("\\s+", " ").trim();
        String desc = node.getContentDescription() == null ? "" : node.getContentDescription().toString().replaceAll("\\s+", " ").trim();
        boolean clickable = node.isClickable();
        boolean editable = node.isEditable();
        boolean scrollable = node.isScrollable();

        // 若是可点容器且自身无文字，尝试合并其直接纯文字子节点文本，压缩列表节点数
        boolean mergedChildrenText = false;
        if (clickable && text.isEmpty() && desc.isEmpty() && !editable && !scrollable) {
            String merged = collectPureTextChildren(node);
            if (!merged.isEmpty()) {
                text = merged;
                mergedChildrenText = true;
            }
        }

        boolean interesting = (clickable || editable || scrollable || !text.isEmpty() || !desc.isEmpty()) && validBounds;
        if (interesting && (!text.isEmpty() || !desc.isEmpty() || !shortId.isEmpty() || clickable || editable)) {
            int idx = outNodes.size() + 1;
            int[] norm = UiSnapshotMath.toNormalizedBounds(
                    boundsPx.left, boundsPx.top, boundsPx.right, boundsPx.bottom, screenW, screenH);
            String tClip = text.length() > 50 ? text.substring(0, 50) : text;
            String dClip = desc.length() > 50 ? desc.substring(0, 50) : desc;
            String flags = UiSnapshotMath.buildCompactFlags(
                    clickable, node.isLongClickable(), editable, scrollable,
                    node.isChecked(), node.isSelected(), node.isFocused(), node.isEnabled());

            var item = new JSONObject().put("i", idx);
            if (!tClip.isEmpty()) item.put("text", tClip);
            if (!dClip.isEmpty() && !dClip.equals(tClip)) item.put("desc", dClip);
            if (!shortId.isEmpty()) item.put("id", shortId);
            if (!cls.isEmpty()) item.put("cls", cls);
            item.put("b", new JSONArray(norm));
            if (!flags.isEmpty()) item.put("flags", flags);

            outJson.put(item);
            outNodes.add(new SnapshotNode(idx, norm, new Rect(boundsPx), cls, tClip, dClip, shortId, clickable, editable, false));
            outRefs.add(AccessibilityNodeInfo.obtain(node));
            outSigs.add(new UiSnapshotMath.NodeSig(cls, tClip, dClip, norm[0], norm[1], norm[2], norm[3]));
        }

        if (mergedChildrenText) return;

        int childCount = node.getChildCount();
        for (int i = 0; i < childCount && visited[0] < MAX_WALK_VISITS; i++) {
            if (outJson.length() >= cap) {
                truncated[0] = true;
                break;
            }
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                try {
                    walkCollectV2(child, depth + 1, visited, cap, screenW, screenH, outJson, outNodes, outRefs, outSigs, truncated);
                } finally {
                    child.recycle();
                }
            }
        }
    }

    private static String collectPureTextChildren(AccessibilityNodeInfo parent) {
        int count = parent.getChildCount();
        if (count <= 0 || count > 6) return "";
        var sb = new StringBuilder();
        for (int i = 0; i < count; i++) {
            AccessibilityNodeInfo c = parent.getChild(i);
            if (c == null) continue;
            try {
                if (c.isClickable() || c.isEditable() || isSensitiveAccessibilityNode(c) || c.getChildCount() > 0) {
                    return "";
                }
                String t = describeNode(c);
                if (!t.isEmpty()) {
                    if (sb.length() > 0) sb.append(' ');
                    sb.append(t);
                }
            } finally {
                c.recycle();
            }
        }
        return sb.toString().trim();
    }

    private static String shortClassName(CharSequence raw) {
        if (raw == null) return "";
        String s = raw.toString();
        int dot = s.lastIndexOf('.');
        return dot >= 0 && dot + 1 < s.length() ? s.substring(dot + 1) : s;
    }

    /** Phase 2：按需调用 API 30+ AccessibilityService.takeScreenshot() 并绘制 Set-of-Mark 标注图（纯内存，不落盘）。 */
    private String captureSomBase64Locked(String pkg, List<SnapshotNode> nodes, int screenW, int screenH) {
        if (ScreenContextExtractor.isSensitivePackage(pkg)) return null;
        long now = SystemClock.elapsedRealtime();
        long prev = LAST_SCREENSHOT_ELAPSED_MS.get();
        if (now - prev < MIN_SCREENSHOT_INTERVAL_MS) {
            return null;
        }
        LAST_SCREENSHOT_ELAPSED_MS.set(now);

        CountDownLatch latch = new CountDownLatch(1);
        AtomicReference<Bitmap> captured = new AtomicReference<>(null);
        try {
            takeScreenshot(Display.DEFAULT_DISPLAY, getMainExecutor(), new TakeScreenshotCallback() {
                @Override
                public void onSuccess(ScreenshotResult screenshot) {
                    try {
                        var hwBuf = screenshot.getHardwareBuffer();
                        var cs = screenshot.getColorSpace();
                        if (hwBuf != null) {
                            try {
                                Bitmap hw = Bitmap.wrapHardwareBuffer(hwBuf, cs);
                                if (hw != null) {
                                    Bitmap sw = hw.copy(Bitmap.Config.ARGB_8888, true);
                                    hw.recycle();
                                    captured.set(sw);
                                }
                            } finally {
                                hwBuf.close();
                            }
                        }
                    } catch (Throwable ignored) {
                    } finally {
                        latch.countDown();
                    }
                }

                @Override
                public void onFailure(int errorCode) {
                    latch.countDown();
                }
            });
            latch.await(2500L, TimeUnit.MILLISECONDS);
        } catch (Throwable ignored) {
            return null;
        }
        Bitmap bmp = captured.getAndSet(null);
        if (bmp == null) return null;
        try {
            return ScreenshotSom.annotateAndEncodeBase64(bmp, nodes, screenW, screenH);
        } finally {
            if (!bmp.isRecycled()) bmp.recycle();
        }
    }

    public static PhoneActionExecutor.Result performUiAct(
            String op, String target, String text, boolean confirmedByUser) {
        var p = new JSONObject();
        try {
            p.put("op", op == null ? "" : op);
            p.put("target", target == null ? "" : target);
            p.put("text", text == null ? "" : text);
        } catch (Exception ignored) {}
        return performUiAct(p, confirmedByUser);
    }

    public static PhoneActionExecutor.Result performUiAct(JSONObject params, boolean confirmedByUser) {
        if (EMERGENCY_ABORTED.get()) {
            return new PhoneActionExecutor.Result(false, "已触发急停，操作已中止。", detailWithCode("emergency_aborted"));
        }
        HeartAccessibilityService svc = INSTANCE.get();
        if (svc == null) {
            return new PhoneActionExecutor.Result(
                    false,
                    "无障碍服务未开启。请在「连接设置 → 跨 App 精准操作」中开启后再试。",
                    detailWithCode("service_disconnected"));
        }
        if (params == null) {
            return new PhoneActionExecutor.Result(false, "界面操作参数为空。", detailWithCode("invalid_params"));
        }
        String op = params.optString("op", "").trim().toLowerCase(Locale.ROOT);
        if (op.isEmpty()) {
            return new PhoneActionExecutor.Result(false, "操作类型不能为空。", detailWithCode("invalid_params"));
        }
        String target = params.optString("target", "");
        String text = params.optString("text", "");
        String beforeHash = svc.quickStateHash();

        PhoneActionExecutor.Result raw = switch (op) {
            case "back" -> svc.performGlobalAction(GLOBAL_ACTION_BACK)
                    ? new PhoneActionExecutor.Result(true, "已执行返回上一页。", detailWithCode("ok"))
                    : new PhoneActionExecutor.Result(false, "返回操作执行失败。", detailWithCode("failed"));
            case "home" -> svc.performGlobalAction(GLOBAL_ACTION_HOME)
                    ? new PhoneActionExecutor.Result(true, "已回到手机桌面。", detailWithCode("ok"))
                    : new PhoneActionExecutor.Result(false, "回桌面操作执行失败。", detailWithCode("failed"));
            case "recents" -> svc.performGlobalAction(GLOBAL_ACTION_RECENTS)
                    ? new PhoneActionExecutor.Result(true, "已打开最近任务。", detailWithCode("ok"))
                    : new PhoneActionExecutor.Result(false, "打开最近任务失败。", detailWithCode("failed"));
            case "scroll_down" -> svc.scrollCurrent(AccessibilityNodeInfo.ACTION_SCROLL_FORWARD, "已向下滚动页面。");
            case "scroll_up" -> svc.scrollCurrent(AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD, "已向上滚动页面。");
            case "click_text" -> svc.clickByText(target, confirmedByUser);
            case "click_id" -> svc.clickById(target, confirmedByUser);
            case "input_text" -> svc.inputText(target, text, false, confirmedByUser);
            case "click_index" -> svc.clickByIndex(params.optLong("snapshot_id", 0L), params.optInt("index", -1), false, confirmedByUser);
            case "long_press" -> params.has("index") && params.optInt("index", -1) > 0
                    ? svc.clickByIndex(params.optLong("snapshot_id", 0L), params.optInt("index", -1), true, confirmedByUser)
                    : svc.tapByNormalizedCoords(params.optInt("x", -1), params.optInt("y", -1), true, confirmedByUser);
            case "tap_xy" -> svc.tapByNormalizedCoords(params.optInt("x", -1), params.optInt("y", -1), false, confirmedByUser);
            case "swipe" -> svc.swipeByNormalizedCoords(
                    params.optInt("x1", -1), params.optInt("y1", -1),
                    params.optInt("x2", -1), params.optInt("y2", -1),
                    params.optInt("duration_ms", 320));
            case "input_and_submit" -> svc.inputAndSubmit(params, confirmedByUser);
            case "wait_ms" -> svc.waitBounded(params.optInt("ms", 600));
            default -> new PhoneActionExecutor.Result(false, "不支持的界面操作：" + op, detailWithCode("unsupported_op"));
        };

        if (!raw.ok()) {
            return raw;
        }
        if (!"wait_ms".equals(op)) {
            svc.waitForWindowSettled();
        }
        String pkgAfter = svc.currentForegroundPackage();
        String hashAfter = svc.quickStateHash();
        boolean changed = beforeHash.isEmpty() || hashAfter.isEmpty() || !beforeHash.equals(hashAfter);
        JSONObject details = raw.details() != null ? raw.details() : new JSONObject();
        try {
            if (!details.has("code")) details.put("code", "ok");
            details.put("pkg_after", pkgAfter);
            details.put("state_hash_after", hashAfter);
            details.put("changed", changed);
        } catch (Exception ignored) {}
        return new PhoneActionExecutor.Result(true, raw.message(), details);
    }

    private PhoneActionExecutor.Result clickByIndex(long snapshotId, int index, boolean longPress, boolean confirmedByUser) {
        if (snapshotId <= 0L || index <= 0) {
            return new PhoneActionExecutor.Result(false, "缺少有效的 snapshot_id 或控件编号。", detailWithCode("invalid_params"));
        }
        SnapshotFrame frame;
        SnapshotNode snapNode;
        AccessibilityNodeInfo nodeRef;
        synchronized (SNAPSHOT_LOCK) {
            frame = cachedSnapshot;
            if (frame == null || frame.snapshotId != snapshotId
                    || (SystemClock.elapsedRealtime() - frame.capturedElapsedMs) > SNAPSHOT_TTL_MS) {
                return new PhoneActionExecutor.Result(
                        false, "页面快照已过期，请重新读取当前界面。", detailWithCode("stale_snapshot"));
            }
            if (index > frame.nodes.size() || index > frame.nodeRefs.size()) {
                return new PhoneActionExecutor.Result(
                        false, "控件编号 #" + index + " 超出当前页面范围。", detailWithCode("invalid_index"));
            }
            snapNode = frame.nodes.get(index - 1);
            AccessibilityNodeInfo rawRef = frame.nodeRefs.get(index - 1);
            nodeRef = rawRef == null ? null : AccessibilityNodeInfo.obtain(rawRef);
        }

        String curPkg = currentForegroundPackage();
        if (ScreenContextExtractor.isSensitivePackage(curPkg)) {
            if (nodeRef != null) nodeRef.recycle();
            return new PhoneActionExecutor.Result(
                    false, "安全拦截：当前处于敏感金融/系统授权页，禁止自动点击。", detailWithCode("sensitive_package"));
        }
        if (!frame.pkg.isEmpty() && !curPkg.isEmpty() && !frame.pkg.equals(curPkg)) {
            if (nodeRef != null) nodeRef.recycle();
            return new PhoneActionExecutor.Result(
                    false, "前台应用已切换，请重新读取界面。", detailWithCode("package_changed"));
        }
        if (snapNode.sensitiveField()) {
            if (nodeRef != null) nodeRef.recycle();
            return new PhoneActionExecutor.Result(
                    false, "安全拦截：禁止自动操作密码或敏感凭据控件。", detailWithCode("sensitive_field"));
        }

        try {
            if (nodeRef == null || !nodeRef.refresh()) {
                return new PhoneActionExecutor.Result(
                        false, "目标控件已失效，请重新读取当前界面。", detailWithCode("node_moved"));
            }
            Rect latestPx = new Rect();
            nodeRef.getBoundsInScreen(latestPx);
            int[] latestNorm = UiSnapshotMath.toNormalizedBounds(
                    latestPx.left, latestPx.top, latestPx.right, latestPx.bottom, frame.screenW, frame.screenH);
            if (UiSnapshotMath.isBoundsMoved(snapNode.boundsNorm(), latestNorm, MAX_BOUNDS_DRIFT_NORM)) {
                return new PhoneActionExecutor.Result(
                        false, "目标控件位置已变动，请重新读取界面防误点。", detailWithCode("node_moved"));
            }

            AccessibilityNodeInfo targetClickable = findClickableTarget(nodeRef);
            AccessibilityNodeInfo inspectTarget = targetClickable != null ? targetClickable : nodeRef;
            try {
                SubtreeCheck check = inspectSubtree(inspectTarget);
                String realLabel = trimSummary(check.safeSummary, !snapNode.text().isEmpty() ? snapNode.text() : snapNode.desc());
                if (realLabel.isEmpty()) realLabel = "控件 #" + index;
                if (!confirmedByUser && (!check.complete || check.highRisk)) {
                    String summary = (longPress ? "长按" : "点击") + "「" + realLabel + "」";
                    String reason = !check.complete
                            ? "安全门禁拦截：该控件层级过深未能完成全子树风险核验，需主人确认。"
                            : "安全门禁拦截：检测到高风险控件「" + realLabel + "」，需主人确认后执行。";
                    return needsConfirmResult(reason, summary);
                }

                boolean ok;
                if (!longPress && targetClickable != null) {
                    ok = targetClickable.performAction(AccessibilityNodeInfo.ACTION_CLICK);
                    if (!ok) {
                        ok = dispatchTapGesture(latestPx.exactCenterX(), latestPx.exactCenterY(), 60L);
                    }
                } else if (longPress && targetClickable != null && targetClickable.isLongClickable()) {
                    ok = targetClickable.performAction(AccessibilityNodeInfo.ACTION_LONG_CLICK);
                    if (!ok) {
                        ok = dispatchTapGesture(latestPx.exactCenterX(), latestPx.exactCenterY(), 600L);
                    }
                } else {
                    ok = dispatchTapGesture(latestPx.exactCenterX(), latestPx.exactCenterY(), longPress ? 600L : 60L);
                }
                return new PhoneActionExecutor.Result(
                        ok,
                        ok ? ((longPress ? "已长按" : "已点击") + "「" + realLabel + "」。") : ("操作「" + realLabel + "」未生效。"),
                        detailWithCode(ok ? "ok" : "gesture_failed"));
            } finally {
                if (targetClickable != null && targetClickable != nodeRef) targetClickable.recycle();
            }
        } finally {
            if (nodeRef != null) nodeRef.recycle();
        }
    }

    private PhoneActionExecutor.Result tapByNormalizedCoords(int normX, int normY, boolean longPress, boolean confirmedByUser) {
        if (normX < 0 || normX > 1000 || normY < 0 || normY > 1000) {
            return new PhoneActionExecutor.Result(false, "坐标超出归一化范围 [0, 1000]。", detailWithCode("invalid_params"));
        }
        AccessibilityNodeInfo root = getTargetWindowRoot();
        if (root == null) {
            return new PhoneActionExecutor.Result(false, "无法获取当前前台页面。", detailWithCode("no_window"));
        }
        try {
            String curPkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            if (ScreenContextExtractor.isSensitivePackage(curPkg)) {
                return new PhoneActionExecutor.Result(
                        false, "安全拦截：禁止在敏感金融/支付/系统授权页执行坐标点击。", detailWithCode("sensitive_package"));
            }
            int[] screen = getScreenSize();
            float px = UiSnapshotMath.toPixelCoord(normX, screen[0]);
            float py = UiSnapshotMath.toPixelCoord(normY, screen[1]);

            AccessibilityNodeInfo hit = findDeepestNodeAt(root, Math.round(px), Math.round(py), 0);
            if (hit == null) {
                // fail-closed：坐标反查不到任何节点时，一律视为高危请求主人确认
                if (!confirmedByUser) {
                    return needsConfirmResult(
                            "安全门禁拦截：该坐标未能解析到无障碍节点，需主人确认后再点击。",
                            (longPress ? "长按坐标 (" : "点击坐标 (") + normX + ", " + normY + ")");
                }
            } else {
                AccessibilityNodeInfo clickable = findClickableTarget(hit);
                AccessibilityNodeInfo checkRoot = clickable != null ? clickable : hit;
                try {
                    SubtreeCheck check = inspectSubtree(checkRoot);
                    String realLabel = trimSummary(check.safeSummary, "(" + normX + "," + normY + ")");
                    if (!confirmedByUser && (!check.complete || check.highRisk)) {
                        return needsConfirmResult(
                                "安全门禁拦截：目标位置涉及高风险控件「" + realLabel + "」，需主人确认后点击。",
                                (longPress ? "长按「" : "点击「") + realLabel + "」");
                    }
                } finally {
                    if (clickable != null && clickable != hit) clickable.recycle();
                    if (hit != root) hit.recycle();
                }
            }

            boolean ok = dispatchTapGesture(px, py, longPress ? 600L : 60L);
            return new PhoneActionExecutor.Result(
                    ok,
                    ok ? ((longPress ? "已长按" : "已点击") + "坐标 (" + normX + "," + normY + ")。") : "手势执行失败。",
                    detailWithCode(ok ? "ok" : "gesture_failed"));
        } finally {
            root.recycle();
        }
    }

    private PhoneActionExecutor.Result swipeByNormalizedCoords(int x1, int y1, int x2, int y2, int durationMs) {
        if (x1 < 0 || x1 > 1000 || y1 < 0 || y1 > 1000 || x2 < 0 || x2 > 1000 || y2 < 0 || y2 > 1000) {
            return new PhoneActionExecutor.Result(false, "滑动坐标超出范围 [0, 1000]。", detailWithCode("invalid_params"));
        }
        String curPkg = currentForegroundPackage();
        if (ScreenContextExtractor.isSensitivePackage(curPkg)) {
            return new PhoneActionExecutor.Result(
                    false, "安全拦截：禁止在敏感金融/系统授权页执行滑动手势。", detailWithCode("sensitive_package"));
        }
        int dur = Math.max(100, Math.min(1500, durationMs));
        int[] screen = getScreenSize();
        float px1 = UiSnapshotMath.toPixelCoord(x1, screen[0]);
        float py1 = UiSnapshotMath.toPixelCoord(y1, screen[1]);
        float px2 = UiSnapshotMath.toPixelCoord(x2, screen[0]);
        float py2 = UiSnapshotMath.toPixelCoord(y2, screen[1]);

        Path path = new Path();
        path.moveTo(px1, py1);
        path.lineTo(px2, py2);
        boolean ok = dispatchStrokeGesture(path, dur);
        return new PhoneActionExecutor.Result(
                ok, ok ? "已完成页面滑动。" : "滑动手势执行失败。", detailWithCode(ok ? "ok" : "gesture_failed"));
    }

    private PhoneActionExecutor.Result inputAndSubmit(JSONObject params, boolean confirmedByUser) {
        String text = params.optString("text", "");
        if (text.isEmpty()) {
            return new PhoneActionExecutor.Result(false, "输入内容不能为空。", detailWithCode("invalid_params"));
        }
        int index = params.optInt("index", -1);
        long snapshotId = params.optLong("snapshot_id", 0L);
        if (index > 0 && snapshotId > 0L) {
            PhoneActionExecutor.Result focusRes = clickByIndex(snapshotId, index, false, confirmedByUser);
            if (!focusRes.ok()) return focusRes;
            sleepInterruptible(160L);
        }
        return inputText(params.optString("target", ""), text, true, confirmedByUser);
    }

    private PhoneActionExecutor.Result waitBounded(int ms) {
        int clamped = Math.max(100, Math.min(3000, ms));
        boolean interrupted = !sleepInterruptible(clamped);
        if (interrupted || EMERGENCY_ABORTED.get()) {
            return new PhoneActionExecutor.Result(false, "等待已被急停中断。", detailWithCode("emergency_aborted"));
        }
        return new PhoneActionExecutor.Result(true, "已等待 " + clamped + "ms。", detailWithCode("ok"));
    }

    private boolean sleepInterruptible(long ms) {
        long deadline = SystemClock.elapsedRealtime() + ms;
        while (SystemClock.elapsedRealtime() < deadline) {
            if (EMERGENCY_ABORTED.get()) return false;
            try {
                Thread.sleep(Math.min(60L, Math.max(10L, deadline - SystemClock.elapsedRealtime())));
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                return false;
            }
        }
        return !EMERGENCY_ABORTED.get();
    }

    /** 动作后等待页面稳定（300ms 无新窗口事件或 1.8s 封顶），避免下一帧读到动画半成品。 */
    private void waitForWindowSettled() {
        long start = SystemClock.elapsedRealtime();
        long quietMs = 300L;
        long maxWaitMs = 1_800L;
        if (!sleepInterruptible(180L)) return;
        while (SystemClock.elapsedRealtime() - start < maxWaitMs) {
            if (EMERGENCY_ABORTED.get()) return;
            long sinceLastEvent = SystemClock.elapsedRealtime() - LAST_CONTENT_EVENT_MS.get();
            if (sinceLastEvent >= quietMs) return;
            if (!sleepInterruptible(80L)) return;
        }
    }

    private boolean dispatchTapGesture(float px, float py, long durationMs) {
        Path path = new Path();
        path.moveTo(px, py);
        return dispatchStrokeGesture(path, durationMs);
    }

    private boolean dispatchStrokeGesture(Path path, long durationMs) {
        if (EMERGENCY_ABORTED.get()) return false;
        GestureDescription gd = new GestureDescription.Builder()
                .addStroke(new GestureDescription.StrokeDescription(path, 0L, Math.max(40L, durationMs)))
                .build();
        CountDownLatch latch = new CountDownLatch(1);
        AtomicBoolean completed = new AtomicBoolean(false);
        Runnable run = () -> {
            boolean accepted = dispatchGesture(gd, new GestureResultCallback() {
                @Override
                public void onCompleted(GestureDescription gestureDescription) {
                    completed.set(true);
                    latch.countDown();
                }

                @Override
                public void onCancelled(GestureDescription gestureDescription) {
                    latch.countDown();
                }
            }, null);
            if (!accepted) latch.countDown();
        };
        if (Looper.myLooper() == Looper.getMainLooper()) {
            run.run();
        } else {
            new Handler(Looper.getMainLooper()).post(run);
        }
        try {
            latch.await(GESTURE_TIMEOUT_MS, TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return false;
        }
        return completed.get();
    }

    private static AccessibilityNodeInfo findDeepestNodeAt(AccessibilityNodeInfo node, int px, int py, int depth) {
        if (node == null || depth > MAX_WALK_DEPTH || !node.isVisibleToUser()) return null;
        Rect r = new Rect();
        node.getBoundsInScreen(r);
        if (!r.contains(px, py)) return null;
        int count = node.getChildCount();
        for (int i = count - 1; i >= 0; i--) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) continue;
            AccessibilityNodeInfo deeper = findDeepestNodeAt(child, px, py, depth + 1);
            if (deeper != null) {
                if (deeper != child) child.recycle();
                return deeper;
            }
            child.recycle();
        }
        return node;
    }

    private String currentForegroundPackage() {
        AccessibilityNodeInfo root = getTargetWindowRoot();
        if (root == null) return "";
        try {
            return root.getPackageName() == null ? "" : root.getPackageName().toString();
        } finally {
            root.recycle();
        }
    }

    private String quickStateHash() {
        AccessibilityNodeInfo root = getTargetWindowRoot();
        if (root == null) return "";
        try {
            String pkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            if (ScreenContextExtractor.isSensitivePackage(pkg)) return "sensitive";
            int[] screen = getScreenSize();
            var sigs = new ArrayList<UiSnapshotMath.NodeSig>();
            int[] visited = new int[]{0};
            collectQuickSigs(root, 0, visited, screen[0], screen[1], sigs);
            return UiSnapshotMath.computeStateHash(pkg, sigs);
        } finally {
            root.recycle();
        }
    }

    private static void collectQuickSigs(
            AccessibilityNodeInfo node, int depth, int[] visited, int w, int h, List<UiSnapshotMath.NodeSig> out) {
        if (node == null || depth > 18 || visited[0] >= 300 || out.size() >= 40) return;
        visited[0]++;
        if (!node.isVisibleToUser() || isSensitiveAccessibilityNode(node)) return;
        String text = node.getText() == null ? "" : node.getText().toString().trim();
        String desc = node.getContentDescription() == null ? "" : node.getContentDescription().toString().trim();
        if (node.isClickable() || node.isEditable() || !text.isEmpty() || !desc.isEmpty()) {
            Rect r = new Rect();
            node.getBoundsInScreen(r);
            int[] n = UiSnapshotMath.toNormalizedBounds(r.left, r.top, r.right, r.bottom, w, h);
            out.add(new UiSnapshotMath.NodeSig(
                    shortClassName(node.getClassName()),
                    text.length() > 30 ? text.substring(0, 30) : text,
                    desc.length() > 30 ? desc.substring(0, 30) : desc,
                    n[0], n[1], n[2], n[3]));
        }
        for (int i = 0; i < node.getChildCount() && visited[0] < 300 && out.size() < 40; i++) {
            AccessibilityNodeInfo c = node.getChild(i);
            if (c != null) {
                try { collectQuickSigs(c, depth + 1, visited, w, h, out); } finally { c.recycle(); }
            }
        }
    }

    private PhoneActionExecutor.Result scrollCurrent(int action, String okMsg) {
        AccessibilityNodeInfo root = getTargetWindowRoot();
        if (root == null) return new PhoneActionExecutor.Result(false, "无法获取当前页面。", detailWithCode("no_window"));
        try {
            String pkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            if (ScreenContextExtractor.isSensitivePackage(pkg)) {
                return new PhoneActionExecutor.Result(false, "安全拦截：禁止在敏感页面滚动。", detailWithCode("sensitive_package"));
            }
            AccessibilityNodeInfo scrollable = findScrollable(root, 0);
            if (scrollable == null) {
                return new PhoneActionExecutor.Result(false, "当前页面没有可滚动区域。", detailWithCode("not_scrollable"));
            }
            try {
                boolean ok = scrollable.performAction(action);
                return new PhoneActionExecutor.Result(ok, ok ? okMsg : "页面已到头，无法继续滚动。", detailWithCode(ok ? "ok" : "scroll_end"));
            } finally {
                if (scrollable != root) scrollable.recycle();
            }
        } finally {
            root.recycle();
        }
    }

    private static AccessibilityNodeInfo findScrollable(AccessibilityNodeInfo node, int depth) {
        if (node == null || depth > 16) return null;
        if (node.isScrollable() && node.isVisibleToUser()) return node;
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) continue;
            AccessibilityNodeInfo found = findScrollable(child, depth + 1);
            if (found != null) {
                if (found != child) child.recycle();
                return found;
            }
            child.recycle();
        }
        return null;
    }

    private PhoneActionExecutor.Result clickByText(String target, boolean confirmedByUser) {
        if (target == null || target.isBlank()) {
            return new PhoneActionExecutor.Result(false, "目标按钮文字不能为空。", detailWithCode("invalid_params"));
        }
        AccessibilityNodeInfo root = getTargetWindowRoot();
        if (root == null) return new PhoneActionExecutor.Result(false, "无法获取当前页面。", detailWithCode("no_window"));
        try {
            List<AccessibilityNodeInfo> matches = root.findAccessibilityNodeInfosByText(target);
            if (matches == null || matches.isEmpty()) {
                return new PhoneActionExecutor.Result(false, "当前页面未找到包含「" + target + "」的控件。", detailWithCode("not_found"));
            }
            String rootPkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            try {
                for (AccessibilityNodeInfo node : matches) {
                    if (node == null || !node.isVisibleToUser() || isSensitiveAccessibilityNode(node)) continue;
                    AccessibilityNodeInfo clickable = findClickableTarget(node);
                    if (clickable == null) continue;
                    try {
                        SubtreeCheck check = inspectSubtree(clickable);
                        if (!confirmedByUser && (ScreenContextExtractor.isSensitivePackage(rootPkg) || !check.complete || check.highRisk)) {
                            String label = trimSummary(check.safeSummary, target);
                            String reason = !check.complete
                                    ? "安全门禁拦截：该按钮层级过深未能完成全子树风险核验，未自动点击。"
                                    : "安全门禁拦截：检测到高风险按钮「" + label + "」，未自动点击，请主人确认后再操作。";
                            return needsConfirmResult(reason, "点击「" + label + "」");
                        }
                        if (clickable.performAction(AccessibilityNodeInfo.ACTION_CLICK)) {
                            return new PhoneActionExecutor.Result(true, "已点击「" + trimSummary(check.safeSummary, target) + "」。", detailWithCode("ok"));
                        }
                    } finally {
                        if (clickable != node) clickable.recycle();
                    }
                }
                return new PhoneActionExecutor.Result(false, "找到了「" + target + "」，但它不可点击。", detailWithCode("not_clickable"));
            } finally {
                for (AccessibilityNodeInfo m : matches) {
                    if (m != null) m.recycle();
                }
            }
        } finally {
            root.recycle();
        }
    }

    private PhoneActionExecutor.Result clickById(String targetId, boolean confirmedByUser) {
        if (targetId == null || targetId.isBlank()) {
            return new PhoneActionExecutor.Result(false, "控件 ID 不能为空。", detailWithCode("invalid_params"));
        }
        AccessibilityNodeInfo root = getTargetWindowRoot();
        if (root == null) return new PhoneActionExecutor.Result(false, "无法获取当前页面。", detailWithCode("no_window"));
        try {
            String fullId = targetId.contains(":id/") ? targetId : (root.getPackageName() + ":id/" + targetId);
            List<AccessibilityNodeInfo> matches = root.findAccessibilityNodeInfosByViewId(fullId);
            if (matches == null || matches.isEmpty()) {
                return new PhoneActionExecutor.Result(false, "当前页面未找到控件 " + targetId + "。", detailWithCode("not_found"));
            }
            String rootPkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            try {
                for (AccessibilityNodeInfo node : matches) {
                    if (node == null || !node.isVisibleToUser() || isSensitiveAccessibilityNode(node)) continue;
                    AccessibilityNodeInfo clickable = findClickableTarget(node);
                    if (clickable == null) continue;
                    try {
                        SubtreeCheck check = inspectSubtree(clickable);
                        if (!confirmedByUser && (ScreenContextExtractor.isSensitivePackage(rootPkg) || !check.complete || check.highRisk)) {
                            String label = trimSummary(check.safeSummary, targetId);
                            String reason = !check.complete
                                    ? "安全门禁拦截：控件层级过深未能完成全子树风险核验，未自动点击。"
                                    : "安全门禁拦截：控件「" + label + "」涉及高风险操作，未自动点击。";
                            return needsConfirmResult(reason, "点击「" + label + "」");
                        }
                        if (clickable.performAction(AccessibilityNodeInfo.ACTION_CLICK)) {
                            return new PhoneActionExecutor.Result(true, "已点击控件「" + trimSummary(check.safeSummary, targetId) + "」。", detailWithCode("ok"));
                        }
                    } finally {
                        if (clickable != node) clickable.recycle();
                    }
                }
                return new PhoneActionExecutor.Result(false, "控件 " + targetId + " 当前不可点击。", detailWithCode("not_clickable"));
            } finally {
                for (AccessibilityNodeInfo m : matches) {
                    if (m != null) m.recycle();
                }
            }
        } finally {
            root.recycle();
        }
    }

    private PhoneActionExecutor.Result inputText(String target, String text, boolean submitIme, boolean confirmedByUser) {
        if (text == null || text.isEmpty()) {
            return new PhoneActionExecutor.Result(false, "输入内容不能为空。", detailWithCode("invalid_params"));
        }
        AccessibilityNodeInfo root = getTargetWindowRoot();
        if (root == null) return new PhoneActionExecutor.Result(false, "无法获取当前页面。", detailWithCode("no_window"));
        try {
            String rootPkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            if (!confirmedByUser && ScreenContextExtractor.isSensitivePackage(rootPkg)) {
                return new PhoneActionExecutor.Result(false, "安全门禁拦截：拒绝向敏感金融/系统页面自动输入文字。", detailWithCode("sensitive_package"));
            }
            var editables = new ArrayList<AccessibilityNodeInfo>();
            findEditables(root, 0, editables);
            try {
                boolean hasExplicitTarget = target != null && !target.isBlank();
                AccessibilityNodeInfo chosen = null;
                for (AccessibilityNodeInfo node : editables) {
                    if (isSensitiveAccessibilityNode(node)) continue;
                    if (hasExplicitTarget) {
                        String desc = describeNodeWithId(node);
                        if (desc.contains(target)) {
                            chosen = node;
                            break;
                        }
                    } else if (node.isFocused()) {
                        chosen = node;
                        break;
                    }
                }
                // P0-2：指定了目标输入框却未找到时，严禁静默回退到页面首个输入框
                if (chosen == null && !hasExplicitTarget && !editables.isEmpty()) {
                    for (AccessibilityNodeInfo node : editables) {
                        if (!isSensitiveAccessibilityNode(node)) {
                            chosen = node;
                            break;
                        }
                    }
                }
                if (chosen == null) {
                    return new PhoneActionExecutor.Result(
                            false,
                            hasExplicitTarget ? ("当前页面未找到目标输入框「" + target + "」。") : "当前页面未找到可输入文本框。",
                            detailWithCode("not_found"));
                }
                String label = describeNodeWithId(chosen);
                if (!confirmedByUser && isHighRiskLabel(label)) {
                    return needsConfirmResult(
                            "安全门禁拦截：拒绝向高风险输入框自动填字。",
                            "在「" + trimSummary(label, "输入框") + "」输入：" + (text.length() > 24 ? text.substring(0, 24) + "…" : text));
                }
                chosen.performAction(AccessibilityNodeInfo.ACTION_FOCUS);
                var args = new Bundle();
                args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text);
                boolean ok = chosen.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
                boolean submitted = false;
                if (ok && submitIme) {
                    sleepInterruptible(120L);
                    submitted = chosen.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.getId());
                }
                String msg = ok
                        ? (submitIme ? (submitted ? "已填入文字并提交搜索。" : "已填入文字（需手动点搜索键）。") : "已填入文字。")
                        : "当前输入框不支持自动填入。";
                var d = detailWithCode(ok ? "ok" : "input_failed");
                try { d.put("ime_submitted", submitted); } catch (Exception ignored) {}
                return new PhoneActionExecutor.Result(ok, msg, d);
            } finally {
                for (AccessibilityNodeInfo n : editables) {
                    if (n != null && n != root) n.recycle();
                }
            }
        } finally {
            root.recycle();
        }
    }

    private static PhoneActionExecutor.Result needsConfirmResult(String message, String confirmSummary) {
        var details = detailWithCode("needs_confirm");
        try {
            details.put("confirm_summary", confirmSummary == null ? "" : confirmSummary);
        } catch (Exception ignored) {}
        return new PhoneActionExecutor.Result(false, message, details);
    }

    private static JSONObject detailWithCode(String code) {
        var obj = new JSONObject();
        try { obj.put("code", code); } catch (Exception ignored) {}
        return obj;
    }

    private static void findEditables(AccessibilityNodeInfo node, int depth, List<AccessibilityNodeInfo> out) {
        if (node == null || depth > 20 || out.size() >= 10) return;
        if (node.isEditable() && node.isVisibleToUser() && !isSensitiveAccessibilityNode(node)) {
            out.add(node);
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                int before = out.size();
                findEditables(child, depth + 1, out);
                if (out.size() == before || out.get(out.size() - 1) != child) {
                    if (!out.contains(child)) child.recycle();
                }
            }
        }
    }

    private static boolean isSensitiveAccessibilityNode(AccessibilityNodeInfo node) {
        if (node == null) return true;
        if (node.isPassword()) return true;
        String id = node.getViewIdResourceName() == null ? "" : node.getViewIdResourceName();
        CharSequence hint = node.getHintText();
        String meta = describeNode(node) + " " + (hint == null ? "" : hint.toString());
        return ScreenContextExtractor.isSensitiveFieldMeta(id, meta, node.getInputType());
    }

    /** 先解析最终会被实际点击的容器节点，再对其整棵子树做高危门禁检查。 */
    private static AccessibilityNodeInfo findClickableTarget(AccessibilityNodeInfo node) {
        AccessibilityNodeInfo cur = node;
        int hops = 0;
        while (cur != null && hops < 5) {
            if (cur.isClickable()) {
                return cur;
            }
            AccessibilityNodeInfo parent = cur.getParent();
            if (cur != node) cur.recycle();
            cur = parent;
            hops++;
        }
        if (cur != null && cur != node) cur.recycle();
        return null;
    }

    private record SubtreeCheck(boolean complete, boolean highRisk, String safeSummary) {}

    private static SubtreeCheck inspectSubtree(AccessibilityNodeInfo root) {
        boolean[] complete = new boolean[]{true};
        boolean[] highRisk = new boolean[]{false};
        int[] visited = new int[]{0};
        var safeSb = new StringBuilder();
        walkSubtreeCheck(root, 0, visited, complete, highRisk, safeSb);
        return new SubtreeCheck(complete[0], highRisk[0], safeSb.toString().trim());
    }

    private static void walkSubtreeCheck(
            AccessibilityNodeInfo node,
            int depth,
            int[] visited,
            boolean[] complete,
            boolean[] highRisk,
            StringBuilder safeSb) {
        if (node == null) return;
        // R2-P0-3：遍历触及深度/节点上限标记为不完整（fail-closed），绝不把截断空串当作安全放行
        if (depth > 8 || visited[0] >= 60) {
            complete[0] = false;
            return;
        }
        visited[0]++;
        // R2-P0-3：跳过敏感凭据子节点，不让密码/验证码/卡号落入摘要回执，同时视作高危上下文
        if (isSensitiveAccessibilityNode(node)) {
            highRisk[0] = true;
            return;
        }
        String own = describeNodeWithId(node);
        if (!own.isEmpty()) {
            if (isHighRiskLabel(own)) {
                highRisk[0] = true;
            }
            if (safeSb.length() < 96) {
                if (safeSb.length() > 0) safeSb.append(' ');
                safeSb.append(own);
            }
        }
        int count = node.getChildCount();
        for (int i = 0; i < count; i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) continue;
            try {
                walkSubtreeCheck(child, depth + 1, visited, complete, highRisk, safeSb);
            } finally {
                child.recycle();
            }
        }
    }

    private static String trimSummary(String fullLabel, String fallback) {
        String s = (fullLabel == null || fullLabel.isBlank()) ? (fallback == null ? "" : fallback) : fullLabel.trim();
        return s.length() > 32 ? s.substring(0, 32) + "…" : s;
    }

    private static String describeNodeWithId(AccessibilityNodeInfo node) {
        String base = describeNode(node);
        String id = node.getViewIdResourceName() == null ? "" : node.getViewIdResourceName();
        int slash = id.indexOf('/');
        String shortId = slash >= 0 ? id.substring(slash + 1) : id;
        if (!base.isEmpty() && !shortId.isEmpty()) return base + " " + shortId;
        return !base.isEmpty() ? base : shortId;
    }

    private static String describeNode(AccessibilityNodeInfo node) {
        String t = node.getText() == null ? "" : node.getText().toString().trim();
        String d = node.getContentDescription() == null ? "" : node.getContentDescription().toString().trim();
        if (!t.isEmpty() && !d.isEmpty() && !t.equals(d)) return t + " " + d;
        return !t.isEmpty() ? t : d;
    }
}
