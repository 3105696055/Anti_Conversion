# Anti_conver

对抗性深度分析系统 — 从 WriteFLow 提取的核心质量保障 harness。

## v2 核心变化

### 评分框架：ARGUE 六维体系（替代原 4 维）

```
Tier 1 — 基础层：①前提完备性  ②事实锚定度
Tier 2 — 结构层：③逻辑链完整性  ④机制穿透力
Tier 3 — 坚固层：⑤反论覆盖度  ⑥结论节制性
```

每维度 1-10 分，全部 ≥ 5.0 且无 missing 追问 = 通过。

### 并行架构

- Judge: 6 维度并行评估（asyncio.gather + Semaphore）
- Devil Advocate: 6 维度并行攻击（双轨：理论分析 + 实例攻击）
- 默认 max_concurrency=3（可在 AntiConver 构造时调整）
- 支持逐维度回调（dimension_score_callback / dimension_criticism_callback）

### 流式中间文本

- RoundRecord 持久化每轮完整分析
- ProgressCallback 推送阶段转换
- DimensionScoreCallback 逐维度推送评分（为 SSE 准备）

## 核心文件

- `src/anti_conver/core/engine.py` — 并行对抗分析引擎
- `src/anti_conver/core/scoring.py` — ARGUE 六维评分框架定义
- `src/anti_conver/core/quality_gate.py` — 动态维度通过判定
- `src/anti_conver/core/debate_graph.py` — 批评生命周期与收敛检测
- `src/anti_conver/agents/judge.py` — 并行 Judge Agent
- `src/anti_conver/agents/devil_advocate.py` — 并行 Devil Advocate Agent
- `src/anti_conver/llm_client.py` — 统一 LLM 客户端
- `src/anti_conver/config.py` — 配置管理

## 运行

```bash
source .env
anti_conver start
anti_conver analyze "测试主题内容"
```

## API Key

```bash
# .env
WRITEFLOW_PROVIDER=minimax
MINIMAX_API_KEY=sk-cp-...
MINIMAX_MODEL=MiniMax-M2.7
MINIMAX_BASE_URL=https://api.minimax.chat/v1
```
