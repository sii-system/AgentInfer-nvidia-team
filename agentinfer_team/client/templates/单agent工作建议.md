> **Example（示例模板）**：运行 `python3 team.py init` 后会生成至项目根目录 `./单agent工作建议.md`（已纳入 `.gitignore`），已内置默认建议，可按需修改。

# 单 agent 工作建议

- 在 AgentInfer Vanilla 中，所有内容都可以改，包括调度算法、框架、缓存、通信、算子，以及 CPU 与 GPU 侧实现。
- 在确保实现正确性与合理性的前提下，以不断提升前向与端到端速度为目标，避免过于防御性的实验与验证拖缓迭代节奏。
- 具体优化目标与评测口径参考 `target.md`。
- 多做 profiling，先定位真实瓶颈再动手优化。
- 优先参考、使用、迁移或修改已有的成熟实现与组件（例如 vLLM、SGLang 中对应模型的实现，以及 DeepGEMM、FlashInfer、FlashAttention 等算子库）；遇到瓶颈时可先调研相关加速方法和算子实现，有明确想法后再自行实现创新或改进方案。
- 必须在 AgentInfer Vanilla 上开发：可以复用或迁移成熟算子及库，但不要把 SGLang、vLLM 等后端整体集成进项目，启动、调度等后端核心组件必须使用 Vanilla 实现。
