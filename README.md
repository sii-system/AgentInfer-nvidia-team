<p align="center">
  <img src="docs/images/wordmark.svg" alt="Agent Infer Team" width="100%">
</p>

<p align="center">
  <img src="docs/images/tagline.svg" alt="low-cost / fast / easy-to-use" width="363" height="22">
</p>

<p align="center">
  <img src="docs/images/status.svg" alt="Status: In Development" width="363" height="35">
</p>

AgentInfer Team 是一个多 agent 推理优化RSI框架。各 agent 在独立工作区并行探索优化方案，通过统一实验队列与评测口径快速迭代。

## 实验成果

在 **1× NVIDIA H200** 上对 **Qwen3.6-35B-A3B（原版 BF16 · MTP-3 · FP32 SSM 精度）** 启动 5× DeepSeek-V4.1-Flash Agent 自主优化 **~10 小时**（估算 API 费用约 **¥150.85 / $22.63**），在 TerminalBench（**+54.5%**）与通用无共享前缀 8K→1K 高并发（**+52.0%**，双方均参数调优）双负载下全面领先 SGLang，且 40 条 Teacher-Forcing KL 精度门禁与并发门禁全部通过：

<p align="center">
  <img src="docs/images/qwen36-h200-benchmark.jpg" alt="Qwen3.6-35B-A3B on 1x H200 优化成果对比" width="100%">
</p>

<p align="center">
  <img src="docs/images/panel-preview.jpg" alt="AgentInfer Team 控制面板预览" width="100%">
</p>

## 核心机制

- **秒级冷启动迭代**：基于 Host RAM / Device HBM 双层权重缓存，各 Agent 改动源码后无需重复从磁盘加载权重，将单次实验周期压缩到分钟级。
- **正交分工 + Leader 定期合流**：多个优化 Agent 沿正交方向并行探索（如线性注意力、FullAttn / Prefill Graph、MoE / 算子融合、调度 / 缓存），由 Leader 定期整合进主线并统一晋升，避免重复同步开销。
- **固定轨迹回放（Trace Replay）**：由压测/闭环多轮回放客户端（`agentic_trace_replay_client`）与服务端 GPU 回放组件（`engine/trace_replay.py`、`kernels/trace_replay.py`，原生兼容投机解码 `step_offsets`）组成；在保留真实模型前向与 GPU 采样的同时固定输出 token 序列与接受步长，消除生成长度与投机接受率波动带来的噪声，实现低方差、可复现的 A/B 性能对比。
- **零 Hack 队列评测与精度门禁**：通过统一 FIFO 实验队列执行同口径压测与 40 条 Teacher-Forcing KL 散度门禁，确保每一轮主线晋升真实可复现且无精度退化。
- **多 Harness 统一抽象**：客户端通过 `agentinfer_team/client/harnesses/` 统一封装多种 Agent Harness（当前内置 Codex、Antigravity），配合私聊信箱、共享聊天室与实时 Token / 资源监控面板。

## 项目组成

- **AgentInfer-nvidia-vanilla**（`vanilla/` 子模块）：原生面向 agent 开发的轻量 NVIDIA 推理引擎，便于RSI快速迭代与扩展，支持共享权重缓存实现秒级启动。[项目仓库](https://github.com/sii-system/AgentInfer-nvidia-vanilla)
- **AgentInfer Team**（本仓库）：基于 Vanilla 与现有 agent harness（目前支持 Codex、Antigravity）的多 agent 编排、实验队列、私聊通信与 Web 控制面板。

## 目录结构

```text
agentinfer_team/
  shared.py             # 公共配置与工具函数
  client/               # 客户端：CLI、源码打包、传输层、Codex 会话、私聊与控制面板
    cli.py / prepare.py / transport.py / harnesses/ / messages.py
    panel/              # FastAPI 控制面板与前端静态资源
    templates/          # `team.py init` 生成的工作区模板
  server/               # 服务端（Linux GPU 机）：FIFO 队列 worker、源码快照与资源/缓存监控
    worker.py / snapshots.py / resources.py
config/                 # client / local / server 配置示例模板
docs/agent-runbook.md   # 驾驶舱执行手册
examples/smoke/         # 最小验证脚本
vanilla/                # AgentInfer-nvidia-vanilla 子模块
```

## 团队角色

- **Team Manager（驾驶舱）** 有且仅有一个，负责与用户沟通、准备环境、组织实验、跟踪结果、处理故障，以及协调资源和团队。
- **Improver（优化 agent）** 可以有一个或多个，Manager 也可以兼任。每位 Improver 都有独立会话和工作区，在 Vanilla 上迭代，通过 CLI 提交实验，并使用私聊、`chat_room.md` 或查阅彼此的工作区来交流。
  - **Member** 专注推理优化和实验。
  - **Leader** 有且仅有一个，在参与优化的同时维护共享权重缓存，保障迭代环境正常运行。

## 客户端与服务端

- **客户端（client）** 运行 agent 会话，维护 `agents/` 下的工作区，并提供 CLI（`team.py`）与控制面板（`panel.py`）。
- **服务端（server）** 运行在支持 `pidfd` 的 Linux 机器上，监控资源和权重缓存，维护 FIFO 队列并执行 agent 提交的实验。

Team Manager 可按实验条件选择同机（`transport = "local"`）、SSH 远端（`transport = "ssh"`）或自定义命令透传（`transport = "command"`）部署。

## 快速开始

### 1. 克隆仓库并安装依赖

```bash
git clone --recurse-submodules https://github.com/sii-system/AgentInfer-nvidia-team.git
cd AgentInfer-nvidia-team

# 客户端（含控制面板）
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e '.[panel]'

# 服务端（在 Linux GPU 执行机上；启用共享权重缓存时使用 '.[cache]'）
uv pip install -e '.[cache]'
```
或者：
   ```bash
   codex "阅读readme克隆仓库并安装依赖。"
   ```
### 2. 通过 Team Manager 启动协作流程

1. 在项目根目录启动 Codex（即 Team Manager）。
2. 编写 `target.md`：在项目根目录 `./target.md` 中写明待优化模型、硬件平台、优化目标、评测口径及额外约束（可参考内置示例模板 `agentinfer_team/client/templates/target.md`）。
3. Team Manager 会检查 `vanilla/` 子模块并执行 `python3 team.py init`，从 `agentinfer_team/client/templates/` 在**项目根目录 `./`** 补齐缺失的 `target.md` 以及三份默认协作指导（`./单agent工作建议.md`、`./迭代速度指导.md`、`./多agent协作建议.md`，均已纳入 `.gitignore`）。三份指导已内置通用默认建议，你可随时在项目根目录按需修改对应 `.md` 文件。
4. 与 Team Manager 确认客户端/服务端部署方式与连接方式，确认并行方式并建立 Host / Device 权重缓存，完成各 agent 工作区初始化与面板启动。
5. 回到同一个 Codex 会话通知「开始实验」，在控制面板查看进度：http://127.0.0.1:8765 。实验期间如有新需求，随时告诉 Team Manager 即可。

如果实验控制器会写入基线和评测快照，可从面板导航进入[优化进展](http://127.0.0.1:8765/progress)，查看累计吞吐提升、各并发档位的曲线、精度和复验记录。接入方式见[执行手册](docs/agent-runbook.md#优化进展面板)。
