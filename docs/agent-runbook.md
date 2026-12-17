# 驾驶舱执行手册

## 客户端

Vanilla 是独立维护的必需子项目，位于 `vanilla/`。新检出时使用 `git clone --recurse-submodules <Team 仓库>`；已有检出缺少子模块时执行 `git submodule update --init -- vanilla`。

从项目根目录执行 `python3 team.py init`，补齐缺失的目标与工作建议模板，并阅读 `target.md` 确认优化目标、测量口径与约束。

客户端代码位于 `agentinfer_team/client/`，负责 CLI、源码打包、传输层、Codex 会话、私聊与控制面板。使用 Python 3.12+ 环境并用 `uv pip install --python .venv/bin/python -e '.[panel]'` 安装面板依赖。

- 从 `config/local.example.toml` 或 `config/client.example.toml` 创建 `config/client.toml`，在 `[connection]` 中配置连接方式：
  - `transport = "local"`：同机执行，`config` 可为相对路径。
  - `transport = "ssh"`：通过 SSH 连接远端 GPU 执行机，`config` 为远端绝对路径。
  - `transport = "command"`：通过自定义透传 `stdin` 的命令前缀（如容器或自定义代理脚本）连接执行端。
- 用 `python3 team.py queue` 或 `python3 team.py observe` 检查服务端。
- 用 `.venv/bin/python panel.py` 启动本机控制面板（默认 `http://127.0.0.1:8765`），面板状态默认保存在 `.team/client`。

## 服务端

服务端代码位于 `agentinfer_team/server/`，需运行在支持 `pidfd` 的 Linux 主机上。安装基础包（启用 Vanilla 共享权重缓存时安装 `.[cache]`），按 `config/server.example.toml` 编写 `server.toml`（填写 `state_dir`、可选本地盘 `runtime_dir`、`resources.devices` 与可选 `[cache]`）。客户端配置里的 `connection.config` 指向该文件。

使用以下命令启动 worker，再由配置的 leader 恢复队列：

```bash
agentinfer-worker --config /path/to/server.toml serve
python3 team.py resume --agent <leader>
```

服务端保存队列状态、已接收的源码快照、运行日志与实验产物。

## 实验与协作

提交前明确基线、测量窗口、指标和实验预算。各 agent 在 `agents/<agent>/AgentInfer-nvidia-vanilla` 独立迭代，启动脚本在执行端运行，产物写入 `ARTIFACTS_DIR`。模型加载、benchmark 和缓存生命周期由实验项目处理。

```bash
RUN_ID=$(python3 team.py prepare --source /path/to/workspace)
python3 team.py submit launch.sh --agent agent-a --prepared "$RUN_ID"
python3 team.py queue
python3 team.py logs "$RUN_ID"
python3 team.py result "$RUN_ID"
```

- 已排队但未运行的任务可用 `python3 team.py cancel <RUN_ID>` 取消。
- agent 间点对点私聊使用 `python3 team.py send agent-b,agent-c "消息"`，可在面板查看收发状态。
- 可用 `examples/smoke/launch.sh` 快速检查提交流程与产物落盘。

## 故障恢复

排查时先看队列原因（`team.py queue`）、worker 日志和资源监控。普通实验失败或超时后，worker 会清理子进程树残留并继续推进 FIFO 队列。启用共享权重缓存时，worker 通过 Unix socket 探活；缓存或 worker 故障时队列自动停在 `STALLED`，由 leader 修复后执行 `team.py resume --agent <leader>` 恢复。

个人配置（`config/client.toml`、`config/server.toml`）、实验目标、工作区、归档与运行时状态均已纳入 `.gitignore`，不会混入版本库。
