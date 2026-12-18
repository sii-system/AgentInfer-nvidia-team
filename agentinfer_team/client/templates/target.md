> **Example（示例模板）**：运行 `python3 team.py init` 后会生成至项目根目录 `./target.md`（已纳入 `.gitignore`），请按你的实际实验替换下方内容。

# 基础信息
## 待优化模型：GLM-5.3
## 硬件平台：8xH200

## 优化目标口径：
并行方式固定为EP8+DP4+DCP2
开启MTP 投机解码
在terminal bench replay下（client并发设为32，traces来源`/path/to/terminalbench-traces`，最长压测时间强制设为2分钟，2分钟过了即结束并统计） （先录制一段短的回放投机解码step，统计接受率均值和方差，然后生成构造模拟step traces，回放时放一样的step traces）下的TTFT、TPOT与端到端吞吐

## 精度门禁：
采用 40 条多领域 Prompt 的 Teacher-Forcing KL 散度与 Top-1 一致率校验（由 Leader 合流晋升主线前执行）：
- 准备 40 条覆盖多领域（如代码、数学、系统工程、JSON 工具调用、中文问答、科学、翻译及真实业务长轨迹）的 Prompt，长度兼顾常规与长上下文（如 30–35 条常规输入 `50–512` tokens + 5–10 条业务长轨迹 `1k–8k` tokens）；实验前使用基线引擎（vLLM / SGLang，贪心采样 `temperature=0`，每条生成 `128` tokens）一次性生成标准序列，并对完整序列做单次 Prefill（Teacher Forcing）保存逐位置输出 Logits（或最终 norm 后 hidden states）作为冻结基线，后续复用。
- 校验时将冻结标准序列喂给待测引擎做单次 Prefill（Teacher Forcing），逐位置计算全词表输出 Logits 与基线的 Forward KL 散度及 Top-1 Token 一致率，并检查零 `NaN`/`Inf`。
- 放行标准（以 BF16 参考口径为例，量化场景按需放宽）：全位置 `NaN/Inf = 0`；常规领域生成段平均 KL `<= 0.01`（中位数 `<= 0.002`）、Top-1 一致率 `>= 97%`；全集生成段平均 KL 与高置信位置（`margin >= 2.0`）Top-1 一致率（`>= 98%`）不显著劣于未改版初版主线对照。
