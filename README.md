# Anti_conver

对抗性深度分析系统。从 [WriteFLow](https://github.com/yourrepo/writeflow) 提取的核心质量保障 harness。

## 核心机制

### 1. 判浅门 (Judge Agent + QualityGate)

四个深度维度，各 1-10 分，及格线 5.0：

- **概念克制** — 是否用术语堆叠制造虚假深刻
- **句子必要性** — 是否存在删掉反而更强的废话
- **层次穿透** — 是否穿透第一层，解释机制/受益者/代价承担者
- **方案具体性** — 方案是否具体，非口号式

**通过条件：** 四项全部 >= 5.0 **且** 所有 depth_questions 的 status 不是 "missing"

### 2. 质疑循环 (Devil Advocate Agent)

六维度二级批判：
- 事实层 / 逻辑层 / 证据层 / 视角层 / 隐含层 / 价值层

核心原则：不是"你说错了"，而是"你的批判方向本身可能错了"

### 3. 辩论图谱 (DebateGraph)

追踪每条质疑的生命周期：
- 提出 → 活跃 → 已解决/已放弃
- 检测重复质疑
- 判断收敛：当所有质疑已解决、连续两轮无新质疑、或只剩轻微级别质疑

## 安装

```bash
cd Anti_conver
pip install -e .
```

## 配置

Anti_conver 复用 WriteFLow 的 `.env` 配置，无需额外设置。

## 使用

```bash
# 检查配置
anti_conver start

# 分析内容
anti_conver analyze "深圳电动车治理的深层矛盾"

# 从文件读取
anti_conver analyze --topic "算法歧视" --file ./argument.txt
```

## 作为库使用

```python
from anti_conver.core.engine import AntiConver

engine = AntiConver(max_rounds=5, min_rounds=2)
result = await engine.analyze(
    topic="深圳电动车治理",
    content="你的论证内容...",
    novelty_assets=[
        {"type": "case", "claim": "...", "why_different": "..."}
    ]
)
print(f"Passed: {result.passed}")
print(f"Scores: {result.scores.to_dict()}")
print(f"Criticisms: {result.criticisms}")
```
