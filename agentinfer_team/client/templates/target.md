> **Example（示例模板）**：运行 `python3 team.py init` 后会生成至项目根目录 `./target.md`（已纳入 `.gitignore`），请按你的实际实验替换下方内容。

# 基础信息
## 待优化模型：GLM-5.3
## 硬件平台：8xH200

## 优化目标口径：
并行方式固定为EP8+DP4+DCP2
开启MTP 投机解码
在terminal bench replay下（client并发设为32，traces来源`/path/to/terminalbench-traces`，最长压测时间强制设为2分钟，2分钟过了即结束并统计） （先录制一段短的回放投机解码step，统计接受率均值和方差，然后生成构造模拟step traces，回放时放一样的step traces）下的TTFT、TPOT与端到端吞吐
