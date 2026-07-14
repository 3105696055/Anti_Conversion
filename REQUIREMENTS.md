# Anti_conver Web UI — 功能需求文档

> 基于 Agent 功能设计框架生成 | 2026-07-13

---

## 一、核心痛点

### 1.1 用户是谁

**AI 辅助深度思考者** — 使用 LLM 进行复杂论证分析的研究者、记者、战略分析师、政策制定顾问。

### 1.2 当前困境

| 痛点 | 描述 |
|------|------|
| **浅层论证不自知** | 人在独立写作时难以察觉自己的论证停在第一层——术语堆砌、逻辑跳跃、方案口号化。缺乏外部批判者指出盲区 |
| **虚假深度陷阱** | "写得很长、术语很多、结构完整"往往被误认为是深度。需要系统性的浅度检测器而非主观评价 |
| **缺少对抗性反馈** | 传统编辑器只能检查语法拼写。真正的论证漏洞需要有人从逻辑、事实、证据、视角、隐含假设、价值预设六个维度逐层质疑 |
| **修订无方向** | 即使意识到论证有问题，也不知道具体该往哪个方向深化——是机制分析不够？是案例不具体？还是解决方案缺乏可操作性？ |
| **单次输出不可信** | 一次性让 LLM 输出"分析报告"不可靠——应该是多轮对抗、逐步收敛的过程，每轮迭代都可见、可追溯 |

### 1.3 用户期望

1. 输入我的论证 → 系统像一个永不满足的批判者一样审视它
2. 看到具体的、可操作的评分和质疑，而非模糊的"写得不错"
3. 根据质疑修订论证 → 系统重新评分 → 循环直到论证真的站得住
4. 整个过程像一份分析报告，而非一个管理后台

---

## 二、与外部模型交互的接口

### 2.1 引擎架构（已有 — 来自 WriteFLow Harness 提取）

```
AnalysisEngine (AntiConver)
  ├── JudgeAgent
  │    输入: {topic, content, novelty_assets, criticisms, materials}
  │    输出: {quality_scores (4-dim 1-10), depth_questions, passed, pass_reason}
  │
  ├── DevilAdvocateAgent
  │    输入: {topic, content, materials, previous_criticisms}
  │    输出: {criticisms (6-dim, threat_leveled), summary, most_damaging}
  │
  ├── QualityGate
  │    输入: {scores, depth_questions}
  │    输出: {passed, reason, failed_dimensions, recommendations}
  │
  └── DebateGraph
       追踪: criticism 生命周期 (created → active → resolved)
       检测: 收敛 (no_new_2rounds | all_resolved | only_minor)
```

### 2.2 Web 层 API 契约

| Method | Route | Request Body | Response | 说明 |
|--------|-------|-------------|----------|------|
| `GET` | `/api/config` | — | `{ok, provider, model, issues}` | 配置状态 |
| `POST` | `/api/tasks` | `{topic, content, novelty_assets?}` | `{task_id, status: "running"}` | 启动分析 |
| `GET` | `/api/tasks/{id}` | — | `TaskDetail` | 轮询任务状态 |
| `POST` | `/api/tasks/{id}/revise` | `{content}` | `{status: "running"}` | 提交修订，触发下一轮 |

**TaskDetail 结构：**

```json
{
  "task_id": "web-20260713...",
  "topic": "...",
  "status": "running | completed | failed",
  "rounds_completed": 2,
  "current_round": {
    "round": 2,
    "scores": {"概念克制": 6.0, "句子必要性": 6.0, "层次穿透": 4.0, "方案具体性": 3.0},
    "passed": false,
    "reason": "shallow_dimensions",
    "depth_questions": [...],
    "criticisms": [...]
  },
  "trace_events": [...],
  "convergence": null | {"is_converged": true, "reason": "all_criticisms_resolved"},
  "result": null | {"passed": true, "final_scores": {...}}
}
```

### 2.3 流式交互时序

```
User                WebUI               Engine              LLM
 │                    │                    │                  │
 │── Submit argument ──→│── POST /api/tasks ──→│                  │
 │                    │                    │── JudgeAgent ────→│
 │                    │  ← polling 1.5s    │←─ scores + dq ────│
 │  ← render scores ──│                    │                  │
 │                    │                    │── DevilAdvocate ──→│
 │                    │  ← polling         │←─ criticisms ────│
 │  ← render crits ───│                    │                  │
 │                    │                    │── QualityGate ────│
 │                    │  ← task updated    │←─ FAILED          │
 │  ← show revision ──│                    │                  │
 │                    │                    │                  │
 │── Revise & Submit ──→│── POST /revise ──→│                  │
 │                    │                    │── JudgeAgent ────→│
 │                    │  ...cycle...       │                  │
 │                    │                    │── Gate PASSED     │
 │  ← convergence ────│                    │                  │
```

---

## 三、前端交互界面

### 3.1 设计语言

**分析报告美学 — Analytical Report Aesthetic**

| 要素 | 决策 |
|------|------|
| 基底 | 暖纸色 `#fbf7f0`，纸张纹理叠加，类印刷品质感 |
| 文字 | Georgia / Noto Serif SC 衬线体主文，system-ui 无衬线标签 |
| 色彩策略 | 基底灰白。色彩 **仅** 用于数据信号，高饱和、大面积 |
| 分栏 | 2 栏不对称：420px 左输入栏 + 弹性右报告区 |
| 关键反模式 | 无卡片阴影、无蓝色主按钮、无 emoji、无居中 hero |

### 3.2 布局结构

```
┌──────────────────────┬──────────────────────────────────────────┐
│                      │                                          │
│   anti_conver (报头)  │  ┌────────────────────────────────────┐ │
│   配置状态条          │  │ ██ 门禁失败 ██ 第 2 轮 / 5        │ │ ← 横贯色带
│                      │  │ 判浅维度未达标 — 层次穿透、         │ │
│   [分析主题]         │  │ 方案具体性低于 5.0 → 返回修订      │ │
│   [你的论证]         │  └────────────────────────────────────┘ │
│   (textarea)         │                                          │
│                      │  深度评分                  21.0 / 40     │
│   [新意资产]         │  ┌────────────────────────────────────┐ │
│   (textarea)         │  │ 概念克制      ████████████████ 5.0 │ │
│                      │  │ 句子必要性    ████████████████ 5.0 │ │
│   [开始分析]          │  │ 层次穿透      ██████░░░░░░░░ 2.0  │ │ ← 红色
│                      │  │ 方案具体性    ██████░░░░░░░░ 2.0  │ │ ← 红色
│   ── 修订区 ──       │  └────────────────────────────────────┘ │
│   门禁失败时出现      │                                          │
│   [修订论证]          │  深度追问 (4)                            │
│   [提交修订]          │  ┃缺失┃ 机制层的替代动力学分析?         │
│                      │  ┃不足┃ 深圳案例的具体化?               │
│   [重置演示]          │  ┃缺失┃ 权力再分配的利益结构?           │
│                      │  ┃缺失┃ 立法方案的可操作性?             │
│                      │                                          │
│                      │  对抗质疑 (10 条)                        │
│                      │  ▓ 逻辑层质疑 (2) ▓                     │
│                      │    ┌ 致命 ┐ "所有人类工作"是全称判断    │
│                      │    ┌ 中等 ┐ 从风险到立法的跳跃无推理    │
│                      │  ▓ 事实层质疑 (1) ▓                     │
│                      │    ┌ 严重 ┐ 17% 数据缺乏来源和口径      │
│                      │  ▓ 隐含层质疑 (1) ▓                     │
│                      │  ▓ 视角层质疑 (1) ▓                     │
│                      │  ▓ 价值层质疑 (1) ▓                     │
│                      │  ▓ 证据层质疑 (1) ▓                     │
│                      │                                          │
│                      │  分析轮次                                │
│                      │  [第1轮:14/40,7条] [第2轮:20/40,3条]    │
│                      │                                          │
│                      │  ✓ 已收敛 — 所有质疑已解决              │
└──────────────────────┴──────────────────────────────────────────┘
```

### 3.3 六种 UI 状态

| 状态 | 触发条件 | 界面表现 |
|------|---------|---------|
| **idle** | 初始加载或重置后 | 右侧报头装饰 + 功能说明 pills |
| **analyzing** | 点击"开始分析"后 | 加载条 + 按钮 disabled + 轮询等待 |
| **results** | 每轮分析完成 | 门禁色带 + 评分 + 追问 + 质疑 + 时间线 |
| **revision** | 门禁失败时 | 左侧出现修订面板，红色边框提示 |
| **converged** | 论证通过或轮次耗尽收敛 | 绿色收敛横幅 |
| **failed** | 最大轮次耗尽仍未通过 | 保留最高分一轮的结果 + 诊断附录 |

### 3.4 色彩信号系统

```css
/* 仅用于数据状态，不在装饰中使用 */
--red:    #d6242c  → 致命威胁、分数 < 5、门禁失败、缺失追问
--orange: #e0551f  → 严重威胁、分数 5-7 偏下
--amber:  #b87a14  → 中等威胁、证据层
--green:  #1a7d4c  → 通过、高分、已答、收敛
--blue:   #2c5ea8  → 视角层
--purple: #6b3fa0  → 隐含层
--teal:   #2d7d82  → 价值层
```

**冲击力体现在：**
1. **门禁色带** — 横贯右侧全宽的失败红/通过绿背景条
2. **威胁等级标签** — 致命/严重用实心高饱和色块（白字红底/白字橙底）
3. **评分条** — 红→橙→绿三阶大色带，32px 高度
4. **维度分组** — 六个质疑维度各用不同颜色左边框区分

### 3.5 关键交互

| 交互 | 行为 |
|------|------|
| 点击维度标题 | 展开/折叠该维度下的质疑卡片 |
| 点击轮次节点 | 切换查看不同轮次的分析结果 |
| 修订区出现 | 自动填入当前论证内容，用户修改后点"提交修订" |
| 收敛后 | 绿色横幅固定显示，修订区消失，时间线显示完整历程 |
| 轮询 | 每 1.5s 拉取 `/api/tasks/{id}`，直到 status 变为 completed/failed |
| 重置 | 恢复 idle 状态，清空所有分析内容 |

---

## 四、待实现文件

| 文件 | 内容 | 状态 |
|------|------|------|
| `Anti_conver/anti_conver_static_preview.html` | 静态预览（纸质感报告风格） | ✅ 已生成 |
| `Anti_conver/src/anti_conver/web.py` | Web 服务后端（HTTP Server + API + 引擎桥接） | 🔲 待实现 |
