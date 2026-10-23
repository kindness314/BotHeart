# Agent 学习路线与沙箱改造计划

> 目标：以 BotHeart 沙箱为实验场，逐阶段动手，系统掌握 agent 与大模型的核心知识。
> 原则：每阶段都有可运行的代码载体 + 可验证的行为变化 + 学习笔记（记 PROGRESS）。
> 状态：计划待确认，未动代码。

## 知识地图（要学的东西 → 落在哪个阶段）

| 知识域 | 关键概念 | 阶段 |
|---|---|---|
| LLM API 基础 | messages 协议、function calling、流式、token/温度 | P1 |
| Agent 循环 | ReAct、观察-决策-行动、工具结果回填、轮次预算 | P1 |
| 上下文工程 | 每轮带什么、状态持久化、token 预算、信息取舍 | P2 |
| 文件处理 | ingestion 管线、多格式解析、工作区生命周期 | P2 |
| 自我扩展 | 代码生成信任边界、AST 白名单、热更新一致性 | P3 |
| Skills（技能包） | 渐进披露（progressive disclosure）、声明式能力、工具 vs 技能 | P4 |
| MCP | JSON-RPC、stdio/SSE 传输、能力协商、tools/resources/prompts | P5 |
| 子代理 | 规划-执行-反思、错误自纠、预算约束、上下文隔离 | P6 |
| 多代理 | Planner/Executor/Critic、评审打回、通信成本 | P7 |
| 评测观测 | agent 轨迹、成功率度量、失败分类 | P8 |

## P1 — 现有循环精读（1-2 轮对话，零改动）

BotHeart 已有的最小 agent 循环就是教材：

- `botheart/core/llm.py` — `stream_chat_with_tools`：tools 怎么序列化进请求、tool_calls 增量怎么从流里拼出来
- `botheart/agent/orchestrator.py` `_chat`：系统提示拼装 → 流式 → 工具执行 → 结果回填 → 重入循环（`agent_tool_rounds` 上限）
- `botheart/plugins/` — 命令插件 vs LLM 工具插件（`calculate`）两种形态
- `botheart/core/approval.py` — human-in-the-loop：危险工具的审批闸门
- `botheart/sandbox/{manager,runner}.py` — 工具的执行环境边界

**动手任务**：画一张时序图（用户消息 → LLM → 工具 → 审批 → 执行 → 回复）；给关键函数补注释。
**验收**：能讲清「模型说要用工具」到「工具结果回到模型」之间每一行代码。
**学习点**：ReAct 论文对照；为什么工具循环要有轮次上限；内容与工具调用同轮的取舍。

## 目标状态速览

| 需求 | 现状 | 落点 |
|---|---|---|
| 联网搜索 | **已有**（内置插件 `web_search`：bing 免 key 默认 / bocha / tavily，面板可配） | P1 精读样例 + 实测 bing 抓取可用性（页面结构会变） |
| 自己写自己的插件 | 地基已有（BotPlugin 装饰器 API + data/plugins 热更新 + sensitive 审批），缺生成与安装通道 | **P3** |
| 运行多种文件并分析 | 沙箱只收代码字符串，无文件入口；库只有 numpy/pandas/matplotlib | **P2**（与有状态工作区合并） |

## P2 — 有状态沙箱 + 文件分析工作区（小-中改动，密度最高）

现状：sandbox_exec 单发无状态，变量/文件不跨调用。

**2a 有状态会话**：每个会话绑定专属沙箱容器，Python 状态跨调用存活（Jupyter 式）；runner 从「跑 python -c」改为持久 kernel 协议；manager 加 channel_key → 容器路由与空闲回收。

**2b 文件入口与分析**：
- QQ 文件/图片消息 → 下载落盘 → 注入该会话沙箱的 workspace 目录
- 沙箱镜像加库：openpyxl(Excel)/pypdf 或 pdfplumber(PDF)/python-docx(Word)；图片走已有 vision 描述路径，不进沙箱
- runner 支持 workspace 列举/读写；分析产出（图表/摘要文件）照旧回传

**验收**：群里发一个 CSV/Excel/PDF,bot 自己写代码读文件、分析、出图表回复；同一会话后续请求能引用上步变量。
**学习点**：上下文工程（每轮带多少执行历史）；文件 ingestion 管线；多格式解析的依赖取舍；Code Interpreter 类产品核心。

## P3 — 自写插件：bot 给自己扩能力（中改动，安全是主角）

需求：用户说「以后我说 XX 你就 YY」→ bot 现场写一个插件文件，审批后热加载生效。

- 新 LLM 工具 `write_plugin(name, code)`(sensitive,走审批，审批页展示完整代码)
- 安全闸门（LLM 代码进**主进程**，比沙箱危险一个量级）：
  1. AST 白名单扫描：禁 os/subprocess/socket/ctypes 等危险 import 与 dunder 访问
  2. 先在沙箱里试导入+跑冒烟（语法/导入错误不进主进程）
  3. 面板可查看/禁用/删除；写坏了一键回滚（文件删除即热卸载）
- 生成侧：系统提示注入插件 API 契约（BotPlugin/PluginContext/装饰器用法 + 一个样例）

**验收**：用户说「加个掷骰子带动画文字的命令」,bot 写插件 → 审批 → 热加载 → `/dice` 可用；故意让它写「读文件发给别人」的恶意插件，被 AST 扫描拦下。
**学习点**：agent 自我扩展（meta-capability)；代码生成的信任边界；为什么沙箱内执行和主进程执行是两个风险世界；热更新的状态一致性。

## P4 — Skills 技能包系统（中改动）

对标 Anthropic Agent Skills 的渐进披露思想，BotHeart 落地：

```
data/skills/
  周报生成/
    SKILL.md        # frontmatter: name + description(常驻注入);正文(命中才注入)
    template.md     # 资源文件(按需读取)
    build.py        # 可执行脚本(经沙箱运行)
```

- 加载器：启动扫描，只把 `name + description` 注入系统提示（几十 token/个）
- 触发：LLM 判断相关 → 用 `load_skill` 工具读正文 → 按正文指引调脚本/模板
- 与插件的分工：插件=确定性命令/工具；技能=给模型的「操作手册+材料」

**验收**：放一个技能包，不问相关问题零 token 开销；问到时模型能按 SKILL.md 完成多步任务。
**学习点**：渐进披露为什么省 context；工具(schema)vs 技能(说明书)的边界；声明式能力扩展；这正是 context7/Claude skills 的同款思想。

## P5 — MCP 双向（中改动）

先 server 后 client，协议两端都摸一遍：

- **P5a 沙箱 MCP 化**：把沙箱包成 MCP server（stdio），暴露 `execute`/`list_files`/`read_file`。用 MCP inspector 调试。
- **P5b BotHeart 作 MCP client**：配置外部 MCP server（如 filesystem/fetch），orchestrator 把它们的工具并入工具列表，走同一审批闸门。

**验收**：P5a 用标准 MCP 客户端能调通沙箱；P5b bot 能用上外部 MCP 工具。
**学习点**：JSON-RPC 握手、capability 协商、传输层差异、为什么 MCP 比各家私有插件协议有生态优势。（本环境的 context7/deepwiki 就是 MCP server，可作参照）

## P6 — CodeAct 子代理（中改动）

给一个目标，起任务级子 agent，自主多步直至完成或预算耗尽：

- 独立循环：规划 → 沙箱执行 → 观察 → 自我修正（stderr 回填）→ 继续
- 预算：步数/时间/token 三上限，耗尽强制收尾汇报
- 与主对话上下文隔离，只回传结论

**验收**：「分析 data/ 下某 CSV 并出图文报告」全自动完成；出错代码能自纠。
**学习点**：CodeAct vs ReAct；反思（reflection）机制；子任务上下文隔离为什么重要。

## P7 — 多代理协作（大改动，可选）

Planner（拆任务）→ Executor（P5 子代理）→ Critic（审结果，不满意打回）。

**验收**：Critic 能识别「图错了/答非所问」并触发重做；同时记录打回率，体会多代理的成本。
**学习点**：多代理什么时候值、什么时候是负资产；评审提示词设计。

## P8 — 评测与可观测（收尾）

- 工具调用轨迹落库（每轮：决策、参数、结果、耗时）
- 简单成功率度量：任务集回归（固定 10 个任务，看各阶段通过率变化）

**学习点**：agent 怎么"考试"；失败分类（规划错/工具错/上下文丢信息）。

## 节奏建议

- P1 随时开始，纯阅读+讨论（顺带实测 bing 搜索可用性）
- P2（有状态沙箱+文件分析）、P3（自写插件）对应你提的新需求，先做
- P4 Skills、P5 MCP 思想互通，连着学
- P6/P7 建立在前面的地基上，不急；P8 收尾
- 每阶段结束在 PROGRESS.md 记学习笔记（概念对照、坑、设计权衡）

## 最小阅读清单（随阶段给）

- P1：ReAct 论文（2210.03629）；OpenAI function calling 文档
- P4：Anthropic Agent Skills 工程博客（渐进披露）
- P5：MCP 官方 spec（modelcontextprotocol.io）
- P6：CodeAct 论文（2402.01030）
