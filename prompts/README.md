# FGO-Guardian 智能体提示词库（Agent Playbook）

本目录沉淀了 **FGO-Guardian v2** 在实机（国服终章 **120 恩奇都 1 拖 5** 柱子战）中验证跑通的完整智能体协作提示词。

> **重要前提**：这些提示词面向具备 **Shell 命令执行 + 文件读写 + 截图视觉识别** 能力的智能体前端（如 **Antigravity / Codex CLI**），底层战斗由 `runtime/bbc-lab`（BBchannel 隔离副本）执行，异常监控由 `guardian_v2/sentinel.py` 负责。

## 推荐用法

1. **启动长期无人值守会话**：将 [`01_unattended_raid_orchestrator.md`](01_unattended_raid_orchestrator.md) 作为首轮任务指令发给智能体，并根据你自己的 Box、目标柱子和礼装持有微调括号内的参数。
2. **需要自动配队或切换户口时**：引用 [`02_trait_team_builder.md`](02_trait_team_builder.md)，让智能体先读你的 `fgo-cn-android-statistics.json` 与 Chaldea 元数据再算 Cost 与低绊梯队。
3. **处理满羁绊与梦火策略时**：引用 [`03_max_bond_and_dreamfire.md`](03_max_bond_and_dreamfire.md)，让智能体通过 `guardian_tk.tcl` 控制 BBC 原生梦火次数与忽略满羁绊开关。
4. **二次开发或校准满仓卖种火时**：引用 [`04_fast_exp_sell_and_redlines.md`](04_fast_exp_sell_and_redlines.md)，保持双门禁防误删红线不被破坏。
