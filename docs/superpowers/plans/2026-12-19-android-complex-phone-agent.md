# Android 复杂多步手机操控（Phone Agent）调研与演进规划

> 状态：已调研归档，待确认后分阶段实施
> 日期：2026-12-19
> 基线版本：Android Companion `v0.12.3`（`versionCode=88`） / Hub `main@f3e958d`

## 1. 背景与目标

当前 BotHeart 伴侣已具备离线唤醒（`WakeWordService`）、悬浮窗直弹宿主（`AssistantWindowHost`，绕过 HyperOS 后台弹窗拦截）、单步系统动作（`PhoneActionExecutor`）以及按需受控无障碍服务（`HeartAccessibilityService`）。

目标是让「心」在**不依赖电脑 / ADB**、且**严格保留现有高危硬门禁与敏感页拦截**的前提下，稳定完成跨 App 多步复杂操作（例如：美团搜奶茶加购、淘宝查快递进度、微信/QQ 跨页发图、B 站/网易云检索播放等）。

---

## 2. 开源探索调研结论

| 开源项目 | 仓库 / 团队 | 核心路线 | 对 BotHeart 的可复用设计 |
|---|---|---|---|
| **DroidRun（现 Mobilerun）** | `droidrun/mobilerun` + `mobilerun-portal` | 原生 Android 无障碍服务 + 覆盖层，输出带索引与坐标的精简 UI 树，支持多步规划与 MCP | **主路线参考**：用 `AccessibilityNodeInfo` 索引号（`#1..#N`）+ 归一化边界坐标替代纯文字匹配，全程无 ADB |
| **Open-AutoGLM** | `zai-org/Open-AutoGLM`（智谱 `AutoGLM-Phone-9B`） | 纯视觉 VLM 读屏 → 直接输出点击/滑动/输入/等待/人工接管（`Takeover`）动作 | **中文 App 适配范式**：「遇登录 / 验证码 / 支付暂停交由人工接管，完成后继续」与现有确认卡天然契合 |
| **Mobile-Agent（v3 / GUI-Owl）** | `X-PLUG/MobileAgent` | **Set-of-Mark（SoM）**（把无障碍框编号直接画在截图上）+ 规划/执行/反思/记忆四模块 | 补齐无文字图标/小程序/WebView/Flutter 树盲区；**状态去重与反思**防连续同屏死循环 |
| **UI-TARS** | `bytedance/UI-TARS`（字节 Seed） | 端到端 GUI 专用视觉定位模型，原生坐标 grounding | 可作为未来可选视觉路由后端（OpenAI 兼容接口），专职纯像素界面定位 |

**推荐总体路线**：**DroidRun 风格索引化无障碍树为主 + Mobile-Agent Set-of-Mark 视觉按需兜底 + Open-AutoGLM 人工接管（Takeover）+ 迷你执行胶囊/急停**。

---

## 3. 现状短板分析（对照当前代码）

1. **控件缺少索引与坐标，手势原语不足**
   - `client/res/xml/heart_accessibility_config.xml` 尚未开启 `canPerformGestures` / `canTakeScreenshot`。
   - `HeartAccessibilityService.inspectScreen()` 仅返回扁平 `{text, desc, id, clickable, editable}`，缺少 `#index` 与 `bounds [x1,y1,x2,y2]`，遇到重名按钮或无字图标必然失灵。
   - `ui_act` 缺少 `click_index`、`tap_xy`、`long_press`、`swipe`、`input_and_submit`、`wait_ms`、`recents`。
2. **无障碍树盲区缺少视觉兜底**
   - 微信小程序、Flutter、WebView、弹窗关闭叉号常无可用节点，需接入 Android API 30+ 原生 `AccessibilityService.takeScreenshot()`（免录屏授权弹窗）并生成 Set-of-Mark 编号标注图按需回传（严禁对敏感包截图，内存态不落盘）。
3. **多步执行时半屏悬浮窗遮挡目标页面**
   - 当前 `AssistantWindowHost` 挂载半屏 `AssistantOverlayView`，跨 App 连续操作时会遮挡下半屏并干扰 `getRootInActiveWindow()`。
   - 需要「执行中迷你状态胶囊」模式（顶部窄条、`FLAG_NOT_FOCUSABLE`，展示当前步数/意图 + 红色一键急停），仅在需要高危确认、人工接管或任务完成时自动展开。
4. **缺少专用多步执行闭环与防死循环反思**
   - 目前复用普通对话工具轮次，缺少独立步骤预算（如 15 步）、操作后页面稳定等待（`wait_idle`）、连续两帧状态哈希相同触发反思换策略，以及 `Takeover` 暂停/续跑协议。
5. **缺少高频复杂任务的直达与配方复用**
   - 每次从桌面探索耗时 10+ 秒且消耗多轮 Token，可引入常用国产 App DeepLink / Intent 快捷表与用户确认成功的轻量步骤配方记忆。

---

## 4. 分阶段实施计划

### Phase 1 — 精准控屏基础升级（优先，解锁约 80% 复杂操作）
- [ ] `client/res/xml/heart_accessibility_config.xml`：新增 `android:canPerformGestures="true"` 与 `android:canTakeScreenshot="true"`。
- [ ] `HeartAccessibilityService.java`：
  - 升级 `inspectScreen()` 返回当帧 `#index`、归一化坐标 `[x1, y1, x2, y2]`、选中/勾选/可滚动状态与窗口包名，并缓存当帧节点快照（绑定递增 `snapshot_id` 防错点）。
  - 扩充 `ui_act` 支持 `click_index`、`tap_xy`、`long_press`、`swipe`、`input_and_submit`（自动触发 IME 搜索/回车）、`wait_ms`、`recents`。
  - **安全硬约束不降级**：`click_index` 与 `tap_xy` 均先命中坐标/节点子树做 `inspectSubtree` 风险核验，仍强制拦截密码框、敏感金融/系统页与高危关键词按钮（支付/转账/下单/删除/发送/授权等），未经主人确认卡放行一律阻断。
- [ ] `AssistantWindowHost.java`：新增**迷你执行胶囊态**（顶部悬浮条，`FLAG_NOT_FOCUSABLE`，显示「第 N/M 步 · 正在…」+ 急停按钮；点击急停立即中断云端 `phone_task` 并收回浮层；遇确认/接管/完成自动还原半屏卡片）。
- [ ] `botheart/core/phone_actions.py`：同步校验新原语参数范围（坐标 `[0, 1000]` 归一化、滑动时长与步数限制、`snapshot_id` 透传）。

### Phase 2 — 视觉 SoM 混合 + 专用多步 Phone Agent 循环
- [ ] 手机端按需截图与 SoM 标注：
  - 基于 `AccessibilityService.takeScreenshot()` 捕获当前屏（严格先校验 `!ScreenContextExtractor.isSensitivePackage(pkg)`），将当前帧可交互节点 `#index` 与边界框绘制到压缩 JPEG 上（纯内存传输、不落盘）。
  - 仅在以下条件按需触发视觉：无障碍树有效节点过少（WebView/Flutter/小程序）、上一步操作无界面变化、或模型显式请求 `need_vision=true`。
- [ ] 云端新增专用 `phone_task_runner` 子循环：
  - 独立步骤预算（默认上限 12–15 步，可中断），每步执行后自动等待页面稳定再观测。
  - 状态哈希去重与反思提示（连续两步屏幕结构/文本无变化时强制提示模型切换策略：滚动/返回/启用视觉 SoM）。
  - 支持 **Takeover 人工接管**协议：识别到登录、滑块验证码、风控验证或高危确认时，暂停循环并通知手机展开提示，用户手动处理完点「继续」后接续执行。
- [ ] 设置项支持可选独立 GUI 视觉模型配置（OpenAI 兼容接口，可挂接 AutoGLM-Phone / UI-TARS / Qwen-VL，未配置时回退现有主视觉模型）。

### Phase 3 — 高频 App 直达与轨迹配方记忆
- [ ] 维护常用国产 App DeepLink / Intent 快捷表（微信/支付宝/淘宝/京东/美团/高德/百度/B 站/网易云等白名单入口），优先 1 步直达目标页。
- [ ] 沉淀经用户确认成功的轻量步骤配方（仅存脱敏操作骨架，不含隐私文本/凭据），同类高频复杂指令优先复用。

---

## 5. 安全与隐私红线（各阶段均不可妥协）

1. **敏感页面零采集**：银行/支付/密码/系统授权等 `ScreenContextExtractor.isSensitivePackage` 页面严禁读取无障碍树、严禁 `takeScreenshot()`、严禁自动点击或输入。
2. **高危动作强确认**：支付、转账、下单、删除、注销、卸载、对外发送消息/发帖、系统授权等动作必须暂停并弹出手机端高危确认卡由主人点击放行。
3. **随时可急停**：多步执行全程展示顶部急停胶囊，点击急停或锁屏息屏立即中止所有待发与执行中动作。
4. **视觉截图不落盘**：SoM 标注图仅用于当轮内存推理，服务端与客户端均不持久化保存。
