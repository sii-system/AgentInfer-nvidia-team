# 驾驶舱执行手册

## 准备

Vanilla 是独立维护的必需子项目，Team 将它放在 `vanilla/`。新检出时可用 `git clone --recurse-submodules <Team 仓库>`，已有检出中缺少子模块时执行 `git submodule update --init -- vanilla`。

从项目根目录执行 `python3 team.py init`，补齐缺失的目标和工作建议。读 `target.md` 确认目标、测量口径和约束。工作区路径、agent 名单、Codex profile 和执行端配置优先沿用现有设置。

- 控制端需要 Codex 和 Python 3.12+。需要面板时，使用 `uv venv .venv` 和 `uv pip install --python .venv/bin/python -e '.[panel]'` 安装。已有可用环境时直接使用。
- 用 `python3 team.py queue` 或 `observe` 检查既有执行端。本机用 `config/local.example.toml`，SSH 用 `config/team.example.toml`，执行端用 `config/runner.example.toml`。把模板复制到本机配置后填实际路径和资源。容器可用 `transport = "command"` 和透传 stdin 的命令前缀。
- Worker 在支持 pidfd 的 Linux 上运行。用 `agentinfer-worker --config <执行端配置> serve` 启动，再以配置里的 leader 用 `team.py resume --agent <leader>` 恢复队列。在已有服务的环境先查看状态。
- 用 `.venv/bin/python panel.py` 打开本机面板。通过 `--config` 切换控制端配置，通过 `--state-dir` 指定面板数据路径。默认访问 `http://127.0.0.1:8765`。

## 实验与协作

提交前明确基线、测量窗口、指标和实验预算。各 agent 在独立工作区迭代，启动脚本在执行端运行，产物写入 `ARTIFACTS_DIR`。模型加载、benchmark 和缓存生命周期由实验项目处理。

```bash
RUN_ID=$(python3 team.py prepare --source /path/to/workspace)
python3 team.py submit launch.sh --agent agent-a --prepared "$RUN_ID"
python3 team.py queue
python3 team.py logs "$RUN_ID"
python3 team.py result "$RUN_ID"
```

队列跨轮继续使用同一个 worker。已排队的 run 可用 `team.py cancel RUN_ID` 取消。agent 可用 `team.py send agent-b,agent-c "消息"` 分别发私聊，在面板查看收发状态。用 `examples/smoke/launch.sh` 可快速检查入口与产物落盘。

## 故障恢复

先看队列原因、worker 日志和资源监控。普通实验失败或超时后，worker 清理残留并推进 FIFO。启用了共享缓存时，使用 Unix socket 探测，缓存或 worker 出现故障时队列停在 `STALLED`，由 leader 修复并恢复。向用户汇报可验证的现象、影响和当前进展。

个人配置、目标、工作建议、实验记录和会话数据只留在工作区。发布模板在 `config/` 和 `agentinfer_team/templates/`，可用最小示例验证发布入口。
