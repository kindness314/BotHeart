package org.botheart.companion;

import android.accessibilityservice.AccessibilityService;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.provider.Settings;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Phase 4：按需开启的受控无障碍服务，支持跨 App 精准探查与点击/输入/滚动。
 * 安全硬门禁：
 * 1. 严格跳过密码输入框与敏感凭据控件，绝不读取其内容。
 * 2. 涉及支付/转账/删除/注销/提交订单/发送等高风险按钮，若未经主人确认卡片点击放行，本机直接硬阻断。
 */
public final class HeartAccessibilityService extends AccessibilityService {
    private static final AtomicReference<HeartAccessibilityService> INSTANCE = new AtomicReference<>(null);
    private static final int MAX_WALK_DEPTH = 28;
    private static final int MAX_WALK_VISITS = 800;

    private static final String[] HIGH_RISK_KEYWORDS = {
            "支付", "付款", "转账", "确认支付", "立即支付", "发红包", "下单", "提交订单", "立即购买",
            "删除", "清空", "注销", "卸载", "重置", "格式化", "恢复出厂", "发送",
            "pay", "transfer", "checkout", "delete", "remove", "uninstall", "send"
    };

    @Override
    protected void onServiceConnected() {
        super.onServiceConnected();
        INSTANCE.set(this);
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        // 按需被动查询，不在后台持续监听/记录用户屏幕活动
    }

    @Override
    public void onInterrupt() {}

    @Override
    public boolean onUnbind(Intent intent) {
        INSTANCE.compareAndSet(this, null);
        return super.onUnbind(intent);
    }

    @Override
    public void onDestroy() {
        INSTANCE.compareAndSet(this, null);
        super.onDestroy();
    }

    public static boolean isConnected() {
        return INSTANCE.get() != null;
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

    public static PhoneActionExecutor.Result inspectScreen(int maxNodes) {
        HeartAccessibilityService svc = INSTANCE.get();
        if (svc == null) {
            return new PhoneActionExecutor.Result(
                    false,
                    "无障碍服务未开启。如需跨 App 精准操作，请在「连接设置 → 跨 App 精准操作」中手动开启。",
                    null);
        }
        AccessibilityNodeInfo root = svc.getRootInActiveWindow();
        if (root == null) {
            return new PhoneActionExecutor.Result(false, "当前未能获取前台窗口节点。", null);
        }
        try {
            int cap = Math.max(1, Math.min(80, maxNodes));
            String pkg = root.getPackageName() == null ? "" : root.getPackageName().toString();
            var nodes = new JSONArray();
            int[] visited = new int[]{0};
            walkCollect(root, 0, visited, cap, nodes);
            var details = new JSONObject()
                    .put("package", pkg)
                    .put("count", nodes.length())
                    .put("nodes_json", nodes.toString());
            return new PhoneActionExecutor.Result(
                    true,
                    "已读取当前页面（" + (pkg.isEmpty() ? "未知应用" : pkg) + "）" + nodes.length() + " 个可见控件。",
                    details);
        } catch (Exception err) {
            return new PhoneActionExecutor.Result(false, "页面探查失败：" + err.getMessage(), null);
        } finally {
            root.recycle();
        }
    }

    private static void walkCollect(
            AccessibilityNodeInfo node, int depth, int[] visited, int cap, JSONArray out) throws Exception {
        if (node == null || depth > MAX_WALK_DEPTH || visited[0] >= MAX_WALK_VISITS || out.length() >= cap) return;
        visited[0]++;
        if (!node.isVisibleToUser() || node.isPassword()) return;

        String text = node.getText() == null ? "" : node.getText().toString().replaceAll("\\s+", " ").trim();
        String desc = node.getContentDescription() == null ? "" : node.getContentDescription().toString().replaceAll("\\s+", " ").trim();
        String id = node.getViewIdResourceName() == null ? "" : node.getViewIdResourceName();
        boolean interesting = node.isClickable() || node.isEditable() || !text.isEmpty() || !desc.isEmpty();
        if (interesting && (!text.isEmpty() || !desc.isEmpty() || !id.isEmpty())) {
            var item = new JSONObject();
            if (!text.isEmpty()) item.put("text", text.length() > 50 ? text.substring(0, 50) : text);
            if (!desc.isEmpty() && !desc.equals(text)) item.put("desc", desc.length() > 50 ? desc.substring(0, 50) : desc);
            if (!id.isEmpty()) {
                int slash = id.indexOf('/');
                item.put("id", slash >= 0 ? id.substring(slash + 1) : id);
            }
            if (node.isClickable()) item.put("clickable", true);
            if (node.isEditable()) item.put("editable", true);
            out.put(item);
        }
        int childCount = node.getChildCount();
        for (int i = 0; i < childCount && visited[0] < MAX_WALK_VISITS && out.length() < cap; i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                try {
                    walkCollect(child, depth + 1, visited, cap, out);
                } finally {
                    child.recycle();
                }
            }
        }
    }

    public static PhoneActionExecutor.Result performUiAct(
            String op, String target, String text, boolean confirmedByUser) {
        HeartAccessibilityService svc = INSTANCE.get();
        if (svc == null) {
            return new PhoneActionExecutor.Result(
                    false,
                    "无障碍服务未开启。请在「连接设置 → 跨 App 精准操作」中开启后再试。",
                    null);
        }
        if (op == null || op.isBlank()) {
            return new PhoneActionExecutor.Result(false, "操作类型不能为空。", null);
        }
        return switch (op) {
            case "back" -> svc.performGlobalAction(GLOBAL_ACTION_BACK)
                    ? new PhoneActionExecutor.Result(true, "已执行返回上一页。", null)
                    : new PhoneActionExecutor.Result(false, "返回操作执行失败。", null);
            case "home" -> svc.performGlobalAction(GLOBAL_ACTION_HOME)
                    ? new PhoneActionExecutor.Result(true, "已回到手机桌面。", null)
                    : new PhoneActionExecutor.Result(false, "回桌面操作执行失败。", null);
            case "scroll_down" -> svc.scrollCurrent(AccessibilityNodeInfo.ACTION_SCROLL_FORWARD, "已向下滚动页面。");
            case "scroll_up" -> svc.scrollCurrent(AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD, "已向上滚动页面。");
            case "click_text" -> svc.clickByText(target, confirmedByUser);
            case "click_id" -> svc.clickById(target, confirmedByUser);
            case "input_text" -> svc.inputText(target, text, confirmedByUser);
            default -> new PhoneActionExecutor.Result(false, "不支持的界面操作：" + op, null);
        };
    }

    private PhoneActionExecutor.Result scrollCurrent(int action, String okMsg) {
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null) return new PhoneActionExecutor.Result(false, "无法获取当前页面。", null);
        try {
            AccessibilityNodeInfo scrollable = findScrollable(root, 0);
            if (scrollable == null) {
                return new PhoneActionExecutor.Result(false, "当前页面没有可滚动区域。", null);
            }
            try {
                boolean ok = scrollable.performAction(action);
                return new PhoneActionExecutor.Result(ok, ok ? okMsg : "页面已到头，无法继续滚动。", null);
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
            return new PhoneActionExecutor.Result(false, "目标按钮文字不能为空。", null);
        }
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null) return new PhoneActionExecutor.Result(false, "无法获取当前页面。", null);
        try {
            List<AccessibilityNodeInfo> matches = root.findAccessibilityNodeInfosByText(target);
            if (matches == null || matches.isEmpty()) {
                return new PhoneActionExecutor.Result(false, "当前页面未找到包含「" + target + "」的控件。", null);
            }
            try {
                for (AccessibilityNodeInfo node : matches) {
                    if (node == null || !node.isVisibleToUser() || node.isPassword()) continue;
                    String label = describeNode(node);
                    if (!confirmedByUser && isHighRiskLabel(label)) {
                        return new PhoneActionExecutor.Result(
                                false,
                                "安全门禁拦截：检测到高风险按钮「" + label + "」，未自动点击，请主人手动操作。",
                                null);
                    }
                    if (clickSelfOrParent(node)) {
                        return new PhoneActionExecutor.Result(true, "已点击「" + (label.isEmpty() ? target : label) + "」。", null);
                    }
                }
                return new PhoneActionExecutor.Result(false, "找到了「" + target + "」，但它不可点击。", null);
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
            return new PhoneActionExecutor.Result(false, "控件 ID 不能为空。", null);
        }
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null) return new PhoneActionExecutor.Result(false, "无法获取当前页面。", null);
        try {
            String fullId = targetId.contains(":id/") ? targetId : (root.getPackageName() + ":id/" + targetId);
            List<AccessibilityNodeInfo> matches = root.findAccessibilityNodeInfosByViewId(fullId);
            if (matches == null || matches.isEmpty()) {
                return new PhoneActionExecutor.Result(false, "当前页面未找到控件 " + targetId + "。", null);
            }
            try {
                for (AccessibilityNodeInfo node : matches) {
                    if (node == null || !node.isVisibleToUser() || node.isPassword()) continue;
                    String label = describeNode(node);
                    if (!confirmedByUser && isHighRiskLabel(label)) {
                        return new PhoneActionExecutor.Result(
                                false,
                                "安全门禁拦截：控件「" + label + "」涉及高风险操作，未自动点击。",
                                null);
                    }
                    if (clickSelfOrParent(node)) {
                        return new PhoneActionExecutor.Result(true, "已点击控件「" + (label.isEmpty() ? targetId : label) + "」。", null);
                    }
                }
                return new PhoneActionExecutor.Result(false, "控件 " + targetId + " 当前不可点击。", null);
            } finally {
                for (AccessibilityNodeInfo m : matches) {
                    if (m != null) m.recycle();
                }
            }
        } finally {
            root.recycle();
        }
    }

    private PhoneActionExecutor.Result inputText(String target, String text, boolean confirmedByUser) {
        if (text == null || text.isEmpty()) {
            return new PhoneActionExecutor.Result(false, "输入内容不能为空。", null);
        }
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null) return new PhoneActionExecutor.Result(false, "无法获取当前页面。", null);
        try {
            var editables = new ArrayList<AccessibilityNodeInfo>();
            findEditables(root, 0, editables);
            try {
                AccessibilityNodeInfo chosen = null;
                for (AccessibilityNodeInfo node : editables) {
                    if (node.isPassword()) continue;
                    if (target != null && !target.isBlank()) {
                        String desc = describeNode(node);
                        if (desc.contains(target)) {
                            chosen = node;
                            break;
                        }
                    } else if (node.isFocused()) {
                        chosen = node;
                        break;
                    }
                }
                if (chosen == null && !editables.isEmpty()) {
                    for (AccessibilityNodeInfo node : editables) {
                        if (!node.isPassword()) {
                            chosen = node;
                            break;
                        }
                    }
                }
                if (chosen == null) {
                    return new PhoneActionExecutor.Result(false, "当前页面未找到可输入文本框。", null);
                }
                String label = describeNode(chosen);
                if (!confirmedByUser && isHighRiskLabel(label)) {
                    return new PhoneActionExecutor.Result(false, "安全门禁拦截：拒绝向高风险输入框自动填字。", null);
                }
                chosen.performAction(AccessibilityNodeInfo.ACTION_FOCUS);
                var args = new Bundle();
                args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text);
                boolean ok = chosen.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
                return new PhoneActionExecutor.Result(ok, ok ? "已填入文字。" : "当前输入框不支持自动填入。", null);
            } finally {
                for (AccessibilityNodeInfo n : editables) {
                    if (n != null && n != root) n.recycle();
                }
            }
        } finally {
            root.recycle();
        }
    }

    private static void findEditables(AccessibilityNodeInfo node, int depth, List<AccessibilityNodeInfo> out) {
        if (node == null || depth > 20 || out.size() >= 10) return;
        if (node.isEditable() && node.isVisibleToUser() && !node.isPassword()) {
            out.add(node);
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                int before = out.size();
                findEditables(child, depth + 1, out);
                if (out.size() == before || out.get(out.size() - 1) != child) {
                    // recycle non-retained nodes
                    if (!out.contains(child)) child.recycle();
                }
            }
        }
    }

    private static boolean clickSelfOrParent(AccessibilityNodeInfo node) {
        AccessibilityNodeInfo cur = node;
        int hops = 0;
        while (cur != null && hops < 5) {
            if (cur.isClickable()) {
                boolean ok = cur.performAction(AccessibilityNodeInfo.ACTION_CLICK);
                if (cur != node) cur.recycle();
                return ok;
            }
            AccessibilityNodeInfo parent = cur.getParent();
            if (cur != node) cur.recycle();
            cur = parent;
            hops++;
        }
        if (cur != null && cur != node) cur.recycle();
        return false;
    }

    private static String describeNode(AccessibilityNodeInfo node) {
        String t = node.getText() == null ? "" : node.getText().toString().trim();
        String d = node.getContentDescription() == null ? "" : node.getContentDescription().toString().trim();
        if (!t.isEmpty() && !d.isEmpty() && !t.equals(d)) return t + " " + d;
        return !t.isEmpty() ? t : d;
    }
}
