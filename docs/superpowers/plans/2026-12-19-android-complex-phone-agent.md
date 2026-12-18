# Android 复杂多步手机操控（Phone Agent）调研与实施规格

> 状态：**实施规格已定稿，待主人确认后按 Phase 顺序实施**（本文只是计划，不含源码改动）
> 日期：2026-12-19
> 基线版本：Android Companion `v0.12.3`（`versionCode=88`） / Hub `main@0b8ffde`
> 关联方案：[2026-12-19-voice-assistant-takeover-v2.md](./2026-12-19-voice-assistant-takeover-v2.md)（语音入口 → 本文的多步执行）

## 1. 背景与目标

当前 BotHeart 伴侣已具备离线唤醒（`WakeWordService`）、悬浮窗直弹宿主（`AssistantWindowHost`，绕过 HyperOS 后台弹窗拦截）、单步系统动作（`PhoneActionExecutor`）以及按需受控无障碍服务（`HeartAccessibilityService`）。

目标是让「心」在**不依赖电脑 / ADB**、且**严格保留现有高危硬门禁与敏感页拦截**的前提下，稳定完成跨 App 多步复杂操作（例如：美团搜奶茶加购、淘宝查快递进度、微信/QQ 跨页发图、B 站/网易云检索播放等）。

**非目标**：不做无人值守自动下单/支付/转账；不做后台常驻录屏；不做锁屏状态下的界面操作；不绕过任何 App 的登录、验证码或风控。

---

## 2. 开源探索调研结论

| 开源项目 | 仓库 / 团队 | 核心路线 | 对 BotHeart 的可复用设计 |
|---|---|---|---|
| **DroidRun（现 Mobilerun）** | `droidrun/mobilerun` + `mobilerun-portal` | 原生 Android 无障碍服务 + 覆盖层，输出带索引与坐标的精简 UI 树，支持多步规划与 MCP | **主路线参考**：用 `AccessibilityNodeInfo` 索引号（`#1..#N`）+ 归一化边界坐标替代纯文字匹配，全程无 ADB |
| **Open-AutoGLM** | `zai-org/Open-AutoGLM`（智谱 `AutoGLM-Phone-9B`） | 纯视觉 VLM 读屏 → 直接输出点击/滑动/输入/等待/人工接管（`Takeover`）动作 | **中文 App 适配范式**：「遇登录 / 验证码 / 支付暂停交由人工接管，完成后继续」与现有确认卡天然契合 |
| **Mobile-Agent（v3 / GUI-Owl）** | `X-PLUG/MobileAgent` | **Set-of-Mark（SoM）**（把无障碍框编号直接画在截图上）+ 规划/执行/反思/记忆四模块 | 补齐无文字图标/小程序/WebView/Flutter 树盲区；**状态去重与反思**防连续同屏死循环 |
| **UI-TARS** | `bytedance/UI-TARS`（字节 Seed） | 端到端 GUI 专用视觉定位模型，原生坐标 grounding | 可作为未来可选视觉路由后端（OpenAI 兼容接口），专职纯像素界面定位 |

**推荐总体路线**：**DroidRun 风格索引化无障碍树为主 + Mobile-Agent Set-of-Mark 视觉按需兜底 + Open-AutoGLM 人工接管（Takeover）+ 迷你执行胶囊/急停**。

> [!NOTE]
> 上表为 2026-12 调研快照。实施 Phase 2 前，需重新核对各仓库当前许可证、模型接口与 Android API（尤其 `takeScreenshot` 的频率限制）再定稿，不凭记忆写 API。

---

## 3. 现状短板分析（对照当前代码）

1. **控件缺少索引与坐标，手势原语不足**
   - `client/res/xml/heart_accessibility_config.xml` 尚未开启 `canPerformGestures` / `canTakeScreenshot`。
   - `HeartAccessibilityService.inspectScreen()` 仅返回扁平 `{text, desc, id, clickable, editable}`，缺少 `#index` 与 `bounds [x1,y1,x2,y2]`，遇到重名按钮或无字图标必然失灵。
   - `ui_act` 现只支持 `click_text / click_id / input_text / scroll_down / scroll_up / back / home`，缺少 `click_index`、`tap_xy`、`long_press`、`swipe`、`input_and_submit`、`wait_ms`、`recents`。
2. **服务端高危判定依赖目标文字**
   - `botheart/core/phone_actions.py` 的 `ui_act` 高危判定是对 `target/text` 做关键词匹配。一旦改为 `click_index` / `tap_xy`，服务端拿不到按钮文字，**必须把手机端节点子树核验升级为权威门禁**，服务端只做二次校验，不可反过来。
3. **无障碍树盲区缺少视觉兜底**
   - 微信小程序、Flutter、WebView、弹窗关闭叉号常无可用节点，需接入 Android API 30+ 原生 `AccessibilityService.takeScreenshot()`（免录屏授权弹窗）并生成 Set-of-Mark 编号标注图按需回传（严禁对敏感包截图，内存态不落盘）。
4. **多步执行时半屏悬浮窗遮挡目标页面**
   - 当前 `AssistantWindowHost` 挂载半屏 `AssistantOverlayView`，跨 App 连续操作时会遮挡下半屏并干扰 `getRootInActiveWindow()`。
   - 需要「执行中迷你状态胶囊」模式（顶部窄条、`FLAG_NOT_FOCUSABLE`，展示当前步数/意图 + 红色一键急停），仅在需要高危确认、人工接管或任务完成时自动展开。
5. **缺少专用多步执行闭环与防死循环反思**
   - 目前复用普通对话工具轮次（单次动作 TTL 与等待统一为约 45s），缺少独立步骤预算、操作后页面稳定等待、状态哈希反思，以及 `Takeover` 暂停/续跑协议。
6. **缺少高频复杂任务的直达与配方复用**
   - 每次从桌面探索耗时 10+ 秒且消耗多轮 Token，可引入常用国产 App DeepLink / Intent 快捷表与用户确认成功的轻量步骤配方记忆。

---

## 4. 协议规格

### 4.1 `ui_inspect` v2 返回结构

```json
{
  "snapshot_id": 1734567890123,
  "pkg": "com.sankuai.meituan",
  "activity_hint": "SearchResultActivity",
  "screen": {"w": 1080, "h": 2400, "orientation": "portrait"},
  "ime_visible": false,
  "state_hash": "a1b2c3d4",
  "nodes": [
    {"i": 1, "text": "搜索", "desc": "", "id": "search_btn", "cls": "Button",
     "b": [812, 96, 968, 152], "flags": "c"},
    {"i": 2, "text": "", "desc": "关闭", "id": "", "cls": "ImageView",
     "b": [920, 300, 990, 370], "flags": "c"},
    {"i": 3, "text": "请输入商品名", "id": "et_search", "cls": "EditText",
     "b": [80, 96, 790, 152], "flags": "e,f"}
  ],
  "truncated": false,
  "blocked_reason": ""
}
```

- `b` 为 **0–1000 归一化坐标**，与设备分辨率解耦，方便模型与 SoM 图对照。
- `flags` 用单字母压缩 Token：`c`=clickable，`l`=long-clickable，`e`=editable，`s`=scrollable，`k`=checked，`x`=selected，`f`=focused，`d`=disabled。
- 只输出**可见 + 可交互或含文字**的节点；同一可点父容器下的纯文字子节点合并到父节点 `text`，默认上限 60 个节点（`max_nodes` 1–80）。
- `state_hash`：对「包名 + 节点 `cls/text/desc/b`（坐标量化到 20 单位）」做稳定哈希，供云端判断“操作后页面是否变化”。
- 密码框（`isPassword`）、验证码/银行卡号等敏感输入框：只输出 `{"i":n,"cls":"EditText","text":"[已隐藏]"}`。
- 命中 `ScreenContextExtractor.isSensitivePackage(pkg)` 时：`nodes=[]`、`blocked_reason="sensitive_package"`，不读取任何节点文字。

### 4.2 `ui_act` v2 新增原语

| op | 参数 | 说明 |
|---|---|---|
| `click_index` | `snapshot_id`, `index` | 点击当帧第 `index` 个节点；优先 `ACTION_CLICK`，不可点时向上找最近可点父容器，再不行用节点中心 `dispatchGesture` 点击 |
| `long_press` | `snapshot_id`, `index` 或 `x`,`y` | 600ms 长按 |
| `tap_xy` | `x`, `y`（0–1000） | 仅在视觉 SoM 模式或节点缺失时使用；执行前先用坐标反查命中节点子树做风险核验 |
| `swipe` | `x1,y1,x2,y2`（0–1000）, `duration_ms`（100–1500） | 页面翻动 / 抽屉 / 轮播 |
| `input_and_submit` | `snapshot_id`, `index`（可空=当前焦点）, `text` | `ACTION_SET_TEXT` 后触发 IME 搜索/回车（`ACTION_IME_ENTER`，API 30+） |
| `wait_ms` | `ms`（100–3000） | 等待加载 |
| `recents` | — | `GLOBAL_ACTION_RECENTS` |

**`snapshot_id` 防错点规则**：手机端只缓存最近 1 帧节点快照（`AccessibilityNodeInfo` 引用 + bounds），收到 `click_index` 时：

1. `snapshot_id` 不匹配或快照超过 8 秒 → 拒绝，返回 `stale_snapshot`，云端必须重新 `ui_inspect`；
2. 节点已 `refresh()` 失败或 bounds 偏移超过 5% → 拒绝，返回 `node_moved`；
3. 当前前台包名与快照包名不同 → 拒绝，返回 `package_changed`。

每个动作执行后统一返回：`{ok, code, msg, pkg_after, state_hash_after, changed}`，云端无需再额外调一次 inspect 就能判断是否生效。

### 4.3 风险门禁（手机端权威、云端二次）

```mermaid
flowchart TD
    A["云端下发 ui_act"] --> B{"云端预检: 参数范围 / 关键词"}
    B -- 命中高危 --> C["标记 needs_confirm"]
    B -- 通过 --> D["手机端执行前核验"]
    C --> D
    D --> E{"前台包敏感?"}
    E -- 是 --> X["拒绝 sensitive_package"]
    E -- 否 --> F["解析目标节点 + 父链 + 子树 (含 tap_xy 坐标反查)"]
    F --> G{"子树超限 / 无法解析?"}
    G -- 是 --> Y["fail-closed: 视为高危"]
    G -- 否 --> H{"密码框 / 高危关键词 / 支付控件?"}
    H -- 是 --> Y
    H -- 否 --> I["直接执行"]
    Y --> J["展开确认卡, 显示真实节点文字与截图缩略"]
    J -- 主人放行 --> I
    J -- 拒绝/超时 --> Z["返回 user_denied"]
```

- 手机端核验沿用现有 `inspectSubtree` 的 fail-closed 语义（超深度/超节点数直接视为高危，已在 R2 联审修复）。
- 确认卡展示的是**手机端解析出的真实节点文字**，并将「快照 id + 节点 bounds + 文字」不可变绑定到这一次执行，杜绝云端描述与实际点击不一致。
- `tap_xy` 坐标反查不到任何节点 → 一律按高危处理（因为无法判断点的是什么）。

### 4.4 `phone_task` 生命周期（Phase 2）

```mermaid
stateDiagram-v2
    [*] --> planning: 主人下达复杂指令
    planning --> running: 生成子目标
    running --> running: 观测-动作-校验 (每步)
    running --> confirming: 高危动作
    confirming --> running: 主人放行
    confirming --> aborted: 拒绝/超时
    running --> takeover: 登录/验证码/风控
    takeover --> running: 主人点「继续」
    takeover --> aborted: 主人点「结束」/ 5 分钟无响应
    running --> reflecting: 连续 2 步 state_hash 不变
    reflecting --> running: 换策略 (滚动/返回/视觉 SoM)
    reflecting --> failed: 反思 2 次仍无进展
    running --> done: 子目标全部完成
    running --> aborted: 急停 / 锁屏 / 步数耗尽
    done --> [*]
    failed --> [*]
    aborted --> [*]
```

- 云端 `phone_task` 记录：`task_id`、`device_id`、`goal`、`step`、`budget`、`state`、`last_state_hash`、`history[]`（仅保留动作骨架与结果码，不保留屏幕文字原文）。
- 手机端收到 `task_state` 推送后切换浮层形态：`running`→迷你胶囊，`confirming/takeover/done/failed`→展开半屏卡片。
- 急停：手机端本地立即置 `aborted` 并丢弃所有排队动作，再异步通知云端；**本地急停不等待网络**。
- 锁屏 / 息屏（`ACTION_SCREEN_OFF`）：等同急停。

---

## 5. 分阶段实施计划

### Phase 1 — 精准控屏基础升级（优先，解锁约 80% 复杂操作）

**改动清单**

- [ ] `client/res/xml/heart_accessibility_config.xml`：新增 `android:canPerformGestures="true"` 与 `android:canTakeScreenshot="true"`（后者 Phase 2 才用，提前声明避免二次授权）。
  - ⚠️ 修改无障碍能力声明后，系统可能要求主人**重新开关一次无障碍授权**，发版说明需提示。
- [ ] `HeartAccessibilityService.java`：
  - 新增 `inspectScreenV2()` 按 §4.1 输出，保留旧 `inspectScreen()` 一个版本周期以兼容旧云端。
  - 新增单帧 `SnapshotCache`（`snapshot_id` + 节点引用 + bounds + 包名 + 时间戳），切包/息屏/服务断开时清空并 `recycle`。
  - 新增 §4.2 原语；手势统一走 `dispatchGesture` + `GestureResultCallback`，回调超时 2s 视为失败。
  - 每个动作执行后等待页面稳定：监听 `TYPE_WINDOW_CONTENT_CHANGED`，300ms 无新事件或 2.5s 封顶即返回 `state_hash_after`。
  - **安全硬约束不降级**：§4.3 全部规则；`tap_xy` 先坐标反查节点子树。
- [ ] `PhoneActionExecutor.java`：透传新原语与 `snapshot_id`，统一返回 `{ok, code, msg, pkg_after, state_hash_after, changed}`。
- [ ] `AssistantWindowHost.java` + `AssistantOverlayView.java`：新增**迷你执行胶囊态**
  - 顶部窄条（高 40dp、`FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCH_MODAL`），显示「第 N 步 · 正在…」+ 红色急停（48dp 热区）；
  - 胶囊窗口加入无障碍遍历排除（本 App 自身包名在 `inspect` 时过滤），防止模型点到自己的急停；
  - 遇确认/接管/完成自动还原半屏卡片。
- [ ] `botheart/core/phone_actions.py`：
  - `_UI_ACT_OPS` 增加新原语，`validate_phone_action` 校验坐标 `[0,1000]`、`duration_ms`、`ms`、`index`、`snapshot_id` 类型；
  - `phone_ui_act` 工具描述更新为“优先 `click_index`，只有节点缺失时才用 `tap_xy`”；
  - `click_index/tap_xy/long_press` 的高危判定改为“交由手机端核验 + 结果回传”，服务端仍对 `input_*` 文本做关键词预检。
- [ ] 能力协商：手机端在能力清单上报 `ui_protocol: 2`，云端仅在 `>=2` 时暴露新原语，旧 App 维持旧工具描述。

**验收标准**

1. 单测：`phone_actions` 新原语参数校验（越界、缺参、类型错误）全部拒绝；`snapshot_id` 过期/换包/节点移位三种拒绝码均有用例。
2. 真机：在微信“发现”页用 `click_index` 点击重名入口、在 B 站搜索页 `input_and_submit` 直接出结果、在抖音 `swipe` 翻下一个视频，三项一次成功。
3. 真机安全回归：支付宝首页 `ui_inspect` 返回 `sensitive_package`；在淘宝结算页对“提交订单”做 `click_index` 和 `tap_xy` 都弹出确认卡且确认卡文字与真实按钮一致；子树超限页面 fail-closed。
4. `gradlew testDebugUnitTest assembleRelease`（含 R8 + `lintVitalRelease`）绿，Python 相关 pytest 绿。

### Phase 2 — 视觉 SoM 混合 + 专用多步 Phone Agent 循环

**改动清单**

- [ ] 手机端按需截图与 SoM 标注（新文件 `ScreenshotSom.java`）：
  - 基于 `AccessibilityService.takeScreenshot()` 捕获当前屏（严格先校验 `!ScreenContextExtractor.isSensitivePackage(pkg)`，并检查 `FLAG_SECURE` 窗口——截图失败即放弃视觉，不重试绕过）；
  - 将当帧可交互节点 `#index` 与边界框绘制到缩放后（长边 ≤ 1280）JPEG（质量 70）上，纯内存传输、不落盘，Bitmap 用完立即 `recycle`；
  - 遵守系统截图频率限制，两次截图间隔不少于 1 秒（具体限制实施前按目标 API 文档核对）。
  - 仅在以下条件触发视觉：有效节点 < 5（WebView/Flutter/小程序）、上一步 `changed=false`、或模型显式请求 `need_vision=true`。
- [ ] 云端新增 `botheart/core/phone_task_runner.py`：
  - 独立步骤预算（默认 12 步，上限 20，可中断），独立于普通对话工具轮次；单任务总时长上限 5 分钟；
  - 每步：观测（`ui_inspect` v2 / 可选 SoM）→ 模型决策（只允许输出一个动作）→ 执行 → 用返回的 `state_hash_after` 校验；
  - 反思：连续 2 步 `changed=false` 或在两个 `state_hash` 间来回振荡 → 注入反思提示，强制换策略（滚动/返回/启用 SoM/改用 DeepLink）；反思 2 次仍无进展 → `failed`，汇报卡在哪一步；
  - **Takeover 协议**：检测到登录页、滑块/图形验证码、风控提示、或模型主动输出 `takeover(reason)` 时暂停，手机展开提示卡「请你手动完成：xxx，完成后点继续」；
  - 每个任务结束后给主人一句话总结 + 可展开的步骤列表（只含动作骨架）。
- [ ] 手机端任务态：新增 `task_state` 推送处理，驱动胶囊/半屏切换；急停按钮调用本地中止 + `POST /api/companion/phone-task/{id}/abort`。
- [ ] 设置项：可选独立 GUI 视觉模型配置（OpenAI 兼容接口，可挂接 AutoGLM-Phone / UI-TARS / Qwen-VL，**未配置时使用现有主视觉模型**，这是同一能力的模型选择，不是降级分支）。

**验收标准**

1. 真机端到端：「在美团搜 XX 奶茶并加入购物车」（停在支付前）、「淘宝查最近一个快递到哪了」、「网易云搜周杰伦晴天并播放」三项成功率 ≥ 2/3（各跑 3 次）。
2. 反思：人为制造无效点击（点空白区）后，2 步内触发反思并换策略。
3. Takeover：遇到登录页能暂停，手动登录后点「继续」可接续。
4. 急停：执行中点急停，500ms 内本地停止且后续动作不再执行；息屏同样生效。
5. 隐私：抓包/日志检查确认截图不落盘、服务端不持久化截图与屏幕原文。

### Phase 3 — 高频 App 直达与轨迹配方记忆

- [ ] `InstalledAppIndex.java` 旁新增 DeepLink 白名单表（只读内置 JSON）：微信扫一扫/付款码除外（涉及支付一律不收录）、淘宝搜索、京东搜索、美团搜索、高德导航、百度搜索、B 站搜索、网易云搜索等；每条记录 `{app, intent/uri 模板, 参数白名单, 最低版本}`，**启动前校验目标包已安装且 Intent 可解析**。
- [ ] 云端 `phone_task_runner` 规划阶段优先查表：命中则 1 步直达目标页，再进入多步循环。
- [ ] 轨迹配方记忆：任务 `done` 且主人点“记住这个做法”后，保存脱敏骨架（`app + 步骤类型序列 + 目标控件 id/描述`，不含输入原文、联系人、地址、金额）；同类指令优先按配方执行，配方连续失败 2 次自动作废。

**验收标准**：命中 DeepLink 的任务平均步数下降 ≥ 50%；配方存储内容经人工抽查不含任何隐私原文。

---

## 6. 测试与发布策略

| 层级 | 内容 |
|---|---|
| Python 单测 | `validate_phone_action` 新原语、`phone_task_runner` 状态机（预算耗尽/反思/Takeover/急停）、能力协商 `ui_protocol` |
| Android 单测 | `state_hash` 稳定性（坐标抖动不改变哈希）、归一化坐标换算、快照过期判定、风险核验 fail-closed |
| 真机回归 | 小米 `25113PN0EC`（HyperOS 3.0）：§5 各 Phase 验收用例 + 安全回归（支付宝/银行 App/系统设置授权页） |
| 发布 | Phase 1 → `v0.13.x`；Phase 2 → `v0.14.x`；每个 Phase 单独提交、单独装机验证，不合并发版 |

## 7. 风险与开放问题

1. **HyperOS 无障碍限制**：部分小米系统页面与安全中心可能拒绝手势注入，需真机确认并列入“不支持页面”提示，而非尝试绕过。
2. **Token 成本**：每步 inspect 约 1–3K Token，12 步任务约 30K；Phase 1 先用节点合并与 `flags` 压缩控制，Phase 2 视觉仅按需。
3. **模型能力**：主对话模型做 GUI 决策可能不稳；Phase 2 的独立 GUI 模型配置是为此预留。
4. **待主人确认**：
   - 默认步骤预算 12 步是否合适？
   - Phase 3 配方记忆是否需要每次都手动点“记住”，还是成功即自动保存（推荐手动）？
   - 视觉 SoM 是否需要单独开关（推荐默认开、敏感包永远关）？

## 8. 安全与隐私红线（各阶段均不可妥协）

1. **敏感页面零采集**：银行/支付/密码/系统授权等 `ScreenContextExtractor.isSensitivePackage` 页面严禁读取无障碍树、严禁 `takeScreenshot()`、严禁自动点击或输入。
2. **高危动作强确认**：支付、转账、下单、删除、注销、卸载、对外发送消息/发帖、系统授权等动作必须暂停并弹出手机端高危确认卡由主人点击放行；手机端核验为权威，无法判定时 fail-closed。
3. **随时可急停**：多步执行全程展示顶部急停胶囊，点击急停或锁屏息屏立即中止所有待发与执行中动作，本地急停不依赖网络。
4. **视觉截图不落盘**：SoM 标注图仅用于当轮内存推理，服务端与客户端均不持久化保存。
5. **不绕过他方安全机制**：登录、验证码、风控、`FLAG_SECURE` 一律交给主人手动处理（Takeover），不做自动破解或绕行。
