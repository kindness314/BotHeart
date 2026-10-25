# BotHeart 四段世界长卷背景 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把管理面板背景重构为机器、数据诞生、陪伴成长、成为人四段连续长卷，并加入时间沉淀转场、原创人物剪影和小栏目边缘动画。

**Architecture:** `story.js` 保留真实事实、六层、摄影机和 rAF 状态；新增 `story-art.js` 负责 Canvas 2D 世界与人物绘制，避免继续扩张单个 800+ 行文件。`navigation.js` 只负责 1200ms 前景镜头，`app.js` 只传当前 `page`，所有画面仍由一个 `#story` Canvas 输出。

**Tech Stack:** 原生 JavaScript、Canvas 2D 路径（即时路径）、CSS、现有 Python + CDP UI 验证器；无新增依赖或外部素材。

**Spec:** `docs/superpowers/specs/2026-10-25-botheart-world-canvas-design.md`

## Global Constraints

- 四段固定为状态→机器、会话→数据诞生、记忆→陪伴成长、配置→成为人。
- 六层只由真实事实驱动；空库没有人物，胸中核心只在第四段且“心”事实齐备时出现。
- 只保留一个完整人物：猫娘，按 Techno Cat Girl（CC BY 4.0）参考描摹成 Canvas 2D 路径（即时路径）；“我”只用一只手表示，不画第二个全身人。
- ≥1100px 为全部 13 页预留约 240px 右侧视觉带；<1100px 省略人物，不裁身体、不压缩正文。
- 跨组 1200ms，只平移世界，不做人物半透明叠影；同组 240ms，摄影机不动。
- 小栏目动画只在边缘播放一次，600–900ms 后稳定；减少动态直接终态。
- 不新增图片、库、后端接口、亲密值或意识/感情结论。
- 遵循现有中文提交格式；不得混入任务板、GitHub 等无关工作区改动。

## Review Focus

- 空库或事实缺失：不能为了构图提前出现猫娘、手、陪伴刻度或心核；Task 2 与 Task 4A 用真实 API 与像素/状态验收。
- 900×640 和 <1100px：不能出现被裁切的人物局部或横向溢出；Task 1/2 分别验布局和人物策略。
- 同组切页与连续滚轮：不能误移动世界摄影机或让边缘动画覆盖正文；Task 4 比较中心与边缘像素。
- 减少动态运行时切换：必须停止 rAF、跳过时间层并保留完整终态；Task 3/4 覆盖。
- 宽屏视觉带加入 13 页后：长日志、QQ 管理、表单与主操作不能溢出或被挤不可见；Task 1 和 Task 5 跑全站与截图复核。

---

### Task 1: 页面契约与统一视觉带

**Files:**
- Modify: `botheart/web/static/app.js:350-360,538-540`
- Modify: `botheart/web/static/index.html:70-75`
- Modify: `botheart/web/static/style.css:175-192,1575-1590`
- Modify: `botheart/web/static/story.js:1-30,74-87`
- Test: `scripts/panel_ui_check.py:3840-3870,4240-4310`

**Interfaces:**
- Consumes: 现有 `TAB_ORDER`、`groupOf(index)`、`BHStory.update`。
- Produces: `BHStory.update({ page?: string })`；`BHStory.getState().page` 返回当前 13 页键，默认 `"status"`。

- [ ] **Step 1: 写失败测试**

在 site/narrative 中加入：
- `切页同步叙事 page`：依次进入 `chat`、`logs`、`persona`、`approvals`，断言 `getState().page` 与页面键一致。
- `13 屏宽屏视觉带`：1266×803、人物事实存在时，每页 `.panel-in` 右缘不超过 `innerWidth - 220`，且无横向溢出。
- `窄屏不为人物压缩正文`：900×640 下 `.panel-in` 不套用 240px 右边距。
- 将 `私设预留位完整可见且不加载现成人物` 替换为 `旧私设预留框已移除`：不存在 `#characterSlot`，页面无 `CHARACTER SLOT / 私设预留`，也不请求人物图片。

- [ ] **Step 2: 运行测试确认 RED**

Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 1266x803 --fresh-data`  
Expected: 新增 page、视觉带或旧预留框移除断言失败；既有无关断言不修改来掩盖失败。

- [ ] **Step 3: 实现页面状态与布局**

- `app.js` 切页时调用 `BHStory.update({ scene: [...][groupOf(index)], page: TAB_ORDER[index] })`。
- `story.js` 合并 `page` 到状态并在 `getState()` 返回，非法/缺失值保持已知页面或默认 `status`，不新增额外路由。
- 删除 `#characterSlot` DOM、CSS 与可见文案。
- ≥1100px 对全部 `.panel .panel-in` 应用一致右侧视觉带；移除仅四页且依赖 `data-story-human` 的旧规则。<1100px 不应用该规则。

- [ ] **Step 4: 运行布局与导航验证**

Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite site --viewport 1266x803`  
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry --viewport 900x640`  
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 900x640 --fresh-data`  
Expected: 窄屏不应用人物视觉带，既有叙事行为不回归。
Expected: 新增契约 PASS，13 屏 loader/无横向溢出/双裁切宽度守恒不回归。

- [ ] **Step 5: 提交**

```bash
git add botheart/web/static/app.js botheart/web/static/index.html botheart/web/static/style.css botheart/web/static/story.js scripts/panel_ui_check.py
git commit -m "feat: 为世界长卷预留统一视觉带"
```

### Task 2: 四段世界长卷与原创人物

**Files:**
- Create: `botheart/web/static/story-art.js`
- Modify: `botheart/web/static/index.html:8-13`
- Modify: `botheart/web/static/story.js` 绘制段（保留事实/层级/摄影机/主循环）
- Test: `scripts/panel_ui_check.py:4280-4420`

**Interfaces:**
- Consumes: Task 1 的 `state.page`、现有 `state.scene`、六层事实、`world.x`、远/中/近速度 0.25/0.58/1.0。
- Produces: `window.BHStoryArt.drawWorld(ctx, frame)`；`frame` 为 `{ W,H,now,dt,state,level,view,world }`。脚本顺序为 `navigation.js → story-art.js → story.js → app.js`。

- [ ] **Step 1: 写失败测试**

替换只检查抽象色块差异的旧断言，新增：
- `四段世界长卷构图可区分`：同一充实事实下进入四个 scene，稳定后两两像素差异 ≥8%。
- `段内真实事实可见性`：01 永无少女；02/03/04 只在 human 后出现人物；03 的年轮随记忆增加；03/04 的“我”只在陪伴事实后出现；胸中核心只在 04 且 level 6 后出现。用视觉带与核心区域像素采样，不只断言状态字段。
- `窄屏不绘制人物局部`：900×640 下人物事实变化不生成人物区域内容，服务器/数据仍可读。
- 保留 `背景世界轴跨组持续位移`、`背景多层视差速度不同` 和地平线位置契约。

- [ ] **Step 2: 运行叙事测试确认 RED**

Run: `timeout 150 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 1266x803 --fresh-data`  
Expected: 四段语义、段内事实可见性失败；不得删除世界轴断言。

- [ ] **Step 3: 实现纯 Canvas 世界绘制**

- `story-art.js` 实现服务器/电脑、连续数据路径、原创少女与中性“我”、年轮/日期、胸中核心；人物函数接受脚点、身高、变体、暖度、核心强度，未来可替换为 `contain` 图片。
- 四槽各画自身阶段，近景只按 `(slot-world.x)*W` 平移，删除 `sceneWeights` 透明度合成；不做槽内硬裁剪。
- 宽屏人物锚点：少女 `W-78`、“我” `W-176`，脚底 `0.72H`；<1100px 不调用人物绘制。
- 01 只画机器；02 数据汇聚成人；03 加入陪伴与成长；04 外部数据退去，核心仅在 level 6 落入少女胸中。
- `story.js` 改为组织 `frame` 并调用 `BHStoryArt.drawWorld`，保留真实事实、年轮的 900ms 首次生成、世界轴与减少动态。

- [ ] **Step 4: 运行四段与真实事实验证**

Run: `node --check botheart/web/static/story-art.js && node --check botheart/web/static/story.js`  
Run: `timeout 150 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 1266x803 --fresh-data`  
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite site --viewport 900x640`  
Expected: 全部 PASS；无脚本异常、无人物图片请求、无横向溢出。

- [ ] **Step 5: 提交**

```bash
git add botheart/web/static/story-art.js botheart/web/static/story.js botheart/web/static/index.html scripts/panel_ui_check.py
git commit -m "feat: 绘制四段世界长卷与原创人物"
```

### Task 3: 时间沉淀跨组镜头

**Files:**
- Modify: `botheart/web/static/navigation.js:16-20`
- Modify: `botheart/web/static/story-art.js`
- Modify: `botheart/web/static/story.js` 世界进度与镜头状态
- Test: `scripts/panel_ui_check.py:2070-2140,4348-4420`

**Interfaces:**
- Consumes: 现有 `bh:shot`、Task 2 `frame.world`。
- Produces: `camera.time = { phase, progress }`；`phase` 仅为 `idle|accelerate|elapse|settle`，供既有摄影机快照反映真实时间层状态。

- [ ] **Step 1: 写失败测试**

- geometry 将 `跨组转场时长 850ms` 改为 `跨组转场时长 1200ms`，实测范围 1080–1320ms；减少动态仍 SKIP 时长并断言无镜头帧。
- narrative 新增 `时间沉淀镜头分阶段且终态清理`：跨组采样依次覆盖 `accelerate → elapse → settle → idle`；三个阶段环境像素均变化，结束后临时时间层不再变化，人物区域不出现多份半透明主体。
- 新增 `减少动态跳过时间沉淀`：减少动态跨组后立刻 `idle`、`world.x` 到目标、无连续 rAF。

- [ ] **Step 2: 运行几何与叙事测试确认 RED**

Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry --viewport 1266x803`  
Expected: 旧 850ms 与新 1200ms 契约不符，时间阶段不存在。

- [ ] **Step 3: 实现三段时间层**

- `DURATION_CROSS_GROUP` 与 `WORLD_MOVE_MS` 改为 1200，前景双裁切仍按同一进度。
- 按世界进度划分 0–15% 加速、15–75% 流逝、75–100% 沉积；绘制无数字时间刻痕、年轮弧、下沉光尘和地面沉积纹。
- 机器→诞生突出数据汇聚，诞生→陪伴突出刻痕/路径，陪伴→成为人突出数据退去/核心落位；人物和服务器不做残影。
- `idle` 时不绘制临时时间层，减少动态直接落位。

- [ ] **Step 4: 运行转场验证**

Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry --viewport 1266x803`  
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry --viewport 1266x803 --reduce-motion`  
Run: `timeout 150 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 1266x803 --fresh-data`  
Expected: 1200ms、三阶段、稳定终态与减少动态全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add botheart/web/static/navigation.js botheart/web/static/story.js botheart/web/static/story-art.js scripts/panel_ui_check.py
git commit -m "feat: 跨组转场呈现时间沉淀"
```

### Task 4: 十三种小栏目边缘动画

**Files:**
- Modify: `botheart/web/static/story-art.js`
- Modify: `botheart/web/static/story.js` 页面变化与一次性边缘进度
- Test: `scripts/panel_ui_check.py` narrative 末尾

**Interfaces:**
- Consumes: Task 1 `state.page`、Task 2 `frame`、Task 3 稳定世界终态。
- Produces: `BHStoryArt.drawPageEdge(ctx, frame, edge)`；`edge={page,start,duration:800,active:false}` 的内部状态由 `story.js` 管理，不新增全局可写接口。

- [ ] **Step 1: 写失败测试**

- `同组边缘动画不改变主体与摄影机`：在同一组两个页面间切换，`world.x` 不变；中心正文区域稳定，右侧视觉带/边缘区域出现对应差异。
- `13 小栏目边缘终态可区分`：同组逐页比较边缘签名，每页与兄弟页不同；跨组主体仍由四段决定。
- `边缘动画一次结束且稳定`：800ms 内有变化，1100ms 与 1500ms 边缘帧一致；连续数据流采样区不得混入该断言。
- `减少动态直接显示边缘终态`：无中间动画且差异仍可见。

- [ ] **Step 2: 运行叙事测试确认 RED**

Run: `timeout 150 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 1266x803 --fresh-data`  
Expected: page 尚未驱动边缘绘制，新增断言失败。

- [ ] **Step 3: 实现页面边缘绘制**

按设计表实现 13 种一次性动作；只修改当前页边缘，持续 800ms，最多 3 个运动光点，alpha ≤0.24。页面变化只重启对应边缘动作，不重置人物、年轮或世界摄影机。窄屏没有安全留白时允许省略动作，不能覆盖正文。

- [ ] **Step 4: 运行边缘与减少动态验证**

Run: `timeout 150 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 1266x803 --fresh-data`  
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite accessibility --viewport 1266x803 --reduce-motion`  
Expected: 同组主体稳定、13 页边缘差异、一次结束与减少动态全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add botheart/web/static/story-art.js botheart/web/static/story.js scripts/panel_ui_check.py
git commit -m "feat: 小栏目增加边缘语义动画"
```

### Task 4A: 猫娘描摹、单手陪伴与视觉带修复

**Files:**
- Modify: `botheart/web/static/story-art.js`
- Modify: `scripts/panel_ui_check.py`
- Modify: `docs/ASSETS.md`

**Interfaces:**
- Consumes: Tasks 1–4 的四段、事实、时间层、边缘动画与 METRICS。
- Produces: 单一猫娘 Canvas 2D 路径（即时路径）、代表“我”的单手 Canvas 2D 路径（即时路径）；不再存在第二全身人物；`METRICS` 提供新人物/手/服务器/边缘头顶几何。

- [ ] **Step 1: 写失败测试**

- `猫娘完整位于实际视口`：1266×803 与 1800×1125 的真实截图/像素采样均包含头、猫耳、连帽上衣、双手、双腿和尾巴；Canvas 最右 24px 对应视口外区域不得被误算为可见，人物右侧至少 16px 视口净距。
- `服务器与数据诞生源可见`：01/02 在右侧视觉带能测到服务器主体，不再被正文卡片遮挡。
- `陪伴只有猫娘与单手`：03/04 有陪伴事实时出现手，无陪伴时消失；不存在第二个人头/躯干。02 不出现手。
- `猫娘参考描摹形态可辨`：猫耳、现代便装、曲线短发和尾巴的实际路径存在；不允许继续沿用旧矩形头/三角裙/直线人形。
- 保留四段、事实门槛、1200ms、边缘动画、减少动态与窄屏契约。

- [ ] **Step 2: 运行 narrative 确认 RED**

Run: `timeout 180 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 1266x803 --fresh-data`
Expected: 旧人物右裁、服务器被遮挡、第二全身人和旧几何形状相关断言失败。

- [ ] **Step 3: 描摹并修复构图**

- 以 `docs/ASSETS.md` 的 Techno Cat Girl 参考描摹猫耳、薄荷短发、黑色连帽衫、尾巴和现代便装；只留 Canvas 路径，不加载图片。
- 用有机曲线画头、猫耳、短发、连帽上衣、双臂、双腿和尾巴，保留少量发丝、帽檐、抽绳、袖口和尾部内描线；移除第二全身人物，改画从视觉带左侧伸向猫娘的手。
- 服务器移到右侧视觉带：01 完整展示，02 缩小放在猫娘左侧，03/04 退为低亮度来源；数据路径仍指向真实来源。
- 人物 Canvas 路径最右不得超过 `W-40`，并考虑画布外扩 24px；边缘头顶净距只按猫娘计算。

- [ ] **Step 4: 验证**

Run: `timeout 180 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --viewport 1266x803 --fresh-data`
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry --viewport 1800x1125`
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite site --viewport 900x640`
Expected: 全部 PASS；主代理随后截取四段并目视确认猫娘美观、完整、单手陪伴与服务器来源。

- [ ] **Step 5: 提交**

```bash
git add botheart/web/static/story-art.js scripts/panel_ui_check.py docs/ASSETS.md
git commit -m "feat: 描摹猫娘并以单手表达陪伴"
```

### Task 5: 文档、真实视觉效果与全站验收

**Files:**
- Modify: `docs/BOTHEART_UI.md`
- Modify: `docs/UI_CHARTER.md`
- Modify: `docs/PROGRESS.md`（只暂存本次新增小节，保留无关未提交内容）
- Verify: `scripts/panel_ui_check.py`

**Interfaces:**
- Consumes: Tasks 1–4 的最终行为与测试证据。
- Produces: 与实现一致的四段世界、1200ms 时间镜头、视觉带和边缘动画规范。

- [ ] **Step 1: 回写规范**

删除“私设预留框”“850ms 跨组”“四栏目抽象构图”旧描述，记录四段叙事、段×事实可见性、1200ms 三阶段、宽屏视觉带、窄屏人物策略和 13 页边缘动作。

- [ ] **Step 2: 跑自动全站矩阵**

Run: `timeout 180 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite all --viewport 1266x803 --fresh-data`  
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry --viewport 900x640`  
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry --viewport 1800x1125`  
Run: `timeout 100 .venv/Scripts/python.exe scripts/panel_ui_check.py --suite all --viewport 1266x803 --reduce-motion`  
Expected: 全绿；若减少动态套件按既有规则 SKIP，记录准确数量。

- [ ] **Step 3: 主代理执行真实视觉验收**

- 在 1266×803 与 1800×1125 对四段分别截图，确认服务器/数据诞生/猫娘与单手陪伴/胸中核心清晰，猫娘全身在视觉带内且没有第二个全身人。
- 对三段跨组各取中帧，确认加速/流逝/沉积可感知、无人物残影、正文可读。
- 900×640 确认无人物局部、无溢出；减少动态确认直接终态。
- 重启 `desktop/dist/BotHeart.exe` 指向本地 8097 预览，走查真实 WebView2。

- [ ] **Step 4: 提交**

```bash
git add docs/BOTHEART_UI.md docs/UI_CHARTER.md
# docs/PROGRESS.md 只暂存本次新增小节
git commit -m "docs: 回写四段世界长卷验收证据"
```
