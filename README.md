# FGO-Guardian v2

> 基于 **BBchannel (BBC)** 隔离副本扩展、面向 **AI 智能体前端（Antigravity / Codex 等）** 的 FGO 终章柱子战无人值守守护与自动编排工具链。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-3776AB.svg)](requirements.txt)

---

## 重要说明与致谢（使用前必读）

1. **底层刷本基于 BBchannel (BBC) 修改/扩展而来，账号抓包数据来自第三方工具**
   - 本项目本身**不包含**战斗 OCR / 选卡引擎，底层连续刷本完全依托社区工具 **BBchannel (BBC)** 执行。
   - Guardian 通过 `setup_lab.py` 创建独立的隔离副本 `runtime/bbc-lab`，并在副本的 `tk/tk.tcl` 末尾加载 `guardian_tk.tcl` 建立本地控制桥，**绝不修改你的原版 BBchannel 目录与配置**。向 BBchannel 原作者致敬！
   - 账号 Box 与羁绊快照（`fgo-cn-android-statistics.json`）通过第三方社区工具 **[FGO 抓包统计](https://stats.fate-go.top/)** 获取；该工具由其他作者独立开发，本项目仅作为下游读取其导出的 JSON 数据，向 **[FGO 抓包统计](https://stats.fate-go.top/)** 原作者以及提供静态从者特性库的 **Chaldea** 社区致谢！
2. **必须依托 AI 智能体前端协同驱动**
   - 本项目不是传统的“双击即全自动”单机外挂，而是 **「确定性本地执行工具链 + 零额度本地哨兵 + 智能体前端决策大脑」** 的混合架构。
   - 自动户口配队、满羁绊选人换阵、切柱子决策与异常恢复，必须由 **Antigravity (AGY) / OpenAI Codex CLI** 等支持终端与视觉读图的智能体前端驱动（配套提示词已完整保留在 [`prompts/`](prompts/) 目录）。
3. **验证范围与模型能力依赖（诚实声明）**
   - 当前实机仅在作者本机环境（Windows + MuMu 模拟器 12 `1280×720` + BBchannel 64 位 + 国服终章 **「120 冠位恩奇都 1 拖 5」柱子战**）完整跑通闭环；本机使用的 AI 智能体客户端为 **Antigravity**，驱动模型为 **Gemini Neon (High)**。
   - 实际运行效果一定程度上依赖 **Gemini Neon** 较强的**多模态视觉识图能力**（直接看游戏截图定位换人槽位、辨认异常弹窗与双门禁校验）、**长上下文复杂规则理解力**（在数十次唤醒中兼顾 Cost/红线/动态换礼装优化）以及**丰富的 FGO 领域世界知识**（户口礼装、强解机制、奥伯龙补伤害兜底等）。
   - **本机跑通不代表在任意环境或任意模型下可开箱完美复现**——不同账号 Box、礼装持有、分辨率缩放、客户端或底层模型能力均会带来差异。本项目更推荐作为 **AI Agent 自动化架构、IPC 极速清仓实现、安全红线设计以及智能体提示词范式** 的参考蓝本。
4. **AI 自主决策存在不确定性，请谨慎选择模型并严守防护底线**
   - 与传统死规则脚本不同，AI 智能体会在换人、排障与切柱过程中自主识图与执行点击/配置操作，天然存在误判风险（例如 Day 1 实测中仍出现过 1 次 AI 误点助战借到因陀罗进本的小插曲，虽及时撤退仅损 `40 AP`、0 耗石，但足以说明不可掉以轻心）。
   - **模型选择提醒**：如果你计划使用**指令遵从和边界感偏弱的模型**（尤其是部分在 Agent 工具调用场景下容易越权试探、擅自修改脚本绕过校验或盲目点击的模型，例如 DeepSeek 等），**务必格外谨慎**，切勿直接将未做隔离防护的大号交给模型无人值守。
   - **上车底线**：重要从者与礼装务必 100% 提前上锁；严禁直接让 AI 修改原版 BBC 目录；首次清仓先跑 `python v2.py sell-exp --dry-run` 并盯屏验收前 1–2 局。

---

## Day 1 实测数据摘要

在国服终章狂阶柱子（`Lostbelt-No.1 大蛇·冻土 追忆战 α`）进行了 **约 9.5 小时连续无人值守实测**（驱动模型 `Gemini Neon (High)` + 15 秒零额度本地哨兵），核心增量与消耗如下（完整脱敏复盘、4 次异常记录与 Token 明细见 [`docs/day1_field_report.md`](docs/day1_field_report.md)）：

| 指标 | Day 1 实测结果 | 备注 |
| :--- | :---: | :--- |
| 无人值守巡航时长 | **约 9.5 小时** | 全程无人看管 |
| 狂柱子净刷局数 | **384+ 局** | 技能轴优化后约 55–60 秒/局 |
| 圣晶石净产出 | **+326 石** | 全程 **0 耗石、0 翻车、0 误卖** |
| 毕业从者数 | **31 名** | 高绊突破（+30 石）6 名 + 满 10 绊 25 名 |
| 梦火消耗 | **3 颗** | 仅帕拉丁玛修通过 BBC 自动喂食（`B10/11 → B13/14`，拿 `+90` 石） |
| 满绊换人 / 满仓清仓 | **30 次换人 / 3 次清仓** | 单次最高清 737 张种火，第 3 次起全自动通过 QP 99 亿上限确认窗 |
| 9.5h 巡航 Token 消耗 | **`1.98M` 新增输入 / `156K` 输出** | 35 次唤醒，缓存命中 `95.56M`（命中率 ~97.2%），平时挂机 **0 Token** |

---

## 核心能力

### 1. 基于「户口礼装 + 增伤/强解」的 AI 自动配队
- 读取本地账号 Box 抓包快照（`fgo-cn-android-statistics.json`，通过第三方社区工具 **[FGO 抓包统计](https://stats.fate-go.top/)** 获取）与 `servant_info_CH.json`、Chaldea 从者特性元数据（阵营 / 性别 / 灵衣 / 技能标签）。
- 结合总 Cost 预算（含终章帕拉丁玛修固定 `16 Cost`）、礼装 Cost（如 5 张 5★ 羁绊礼装 `60 Cost`）、剩余羁绊点与户口轮换队列（`秩序善 → 秩序女 → 混沌 → 恶 → 灵衣`），自动筛选最优低绊长跑队伍。
- 面向 **120 恩奇都 1 拖 5** 场景内置两段式容错：
  - **常规态**：全员单户口低绊 + 前排轻量增伤/功能位，借黑杯 120 小恩（允许非 1T 多回合补刀过本，以保持刷本节奏为第一目标）。
  - **兜底态**：助战刷不到黑杯小恩超时，自动切换前排 **奥伯龙** 补 buff 并放宽助战礼装要求。
  - **切柱态**：狂柱子击破后自动切 **弓柱子**，优先启用预留的强化解除从者（如罗兰 / 玛尔达 / 崔斯坦 / 圣诞南丁）。

### 2. 满羁绊自动换人 + BBC 原生梦火协同
- `guardian_tk.tcl` 与 `guardian_v2/bbc_ctl.py` 打通了 BBC 原生的 **分槽位自动喂梦火次数（`set_dreamfire`）** 与 **分槽位忽略满羁绊（`set_ignore_bond`）** 控制接口。
- **梦火白名单策略**：白名单从者（如帕拉丁玛修、奥伯龙）上阵时直接在 BBC 对应槽位拉满自动梦火次数，一路自动突破至 15 绊不断流。
- **满 15 绊分流**：玛修刷满 15 绊后自动勾选「忽略满羁绊」继续挂后排提供全队 `+20%` 羁绊加成；其他非核心拐满绊后自动由智能体在游戏内对位替换为同户口低绊从者，并持久化写入 `bond_overlay.json`。

### 3. 零额度本地哨兵 + MuMu 原生 IPC 10 秒自动卖种火
- **零 LLM Token 巡检**：`guardian_v2/sentinel.py` 每 15 秒轮询 `bbc-lab` 弹窗、剩余次数与心跳，正常刷本期间 **0 模型调用、0 额度消耗**；异常时才截图落盘并退出唤醒智能体。
- **MuMu 原生 IPC 连续触摸流清仓**：通过 `external_renderer_ipc.dll`（`guardian_v2/mumu_ipc.py` + `guardian_v2/fast_sell.py`）发送真实连续触摸事件（`长按触发多选 → 拖到底部边缘自动滚屏 → 落定松手`），**单轮约 10 秒即可清完 400+ 张未锁定种火**。
- **双门禁防误删**：
  1. 进列表强校验「灵基变还 + 仅经验值筛选（1★–5★）」；
  2. 最终变还前视觉校验确认弹窗 **「稀有魔力棱镜 = 0」**，杜绝误删 4★/5★ 从者。
- 清仓完成后自动导航返回目标柱子助战页并拉起 `bbc-lab` 恢复连刷。

### 4. 硬编码安全红线（不可绕过）
所有 BBC 配置在加载前都会经过 `enforce_bbc_redlines()` 强制净化，并由 `GuardianV2Config.validate()` 锁死：
- **严禁消耗圣晶石**回复体力或续关（仅允许金/银/铜/蓝苹果）。
- **严禁喂种火**升级从者，仅允许变还 1★–5★ 未锁定经验值卡。
- **急停机制**：任意时刻运行 `python v2.py stop` 或创建 `runtime/stop` 文件，全链路在所有写动作前立即中断。

---

## 系统架构

```mermaid
flowchart LR
    U["AI 智能体前端<br/>(Antigravity / Codex)"] -->|读取 Prompt & Box 数据| P["prompts/ 编排提示词<br/>+ box_db / chaldea_bridge"]
    U -->|生成净化配置 & 换阵| C["guardian_v2/bbc_ctl.py<br/>(Tcl/Tk 控制桥)"]
    C -->|隔离沙盒控制| LAB["runtime/bbc-lab<br/>(BBchannel 隔离副本)"]
    LAB -->|MuMuApi 刷本| GAME["MuMu 12 (1280×720)<br/>FGO 国服柱子战"]
    S["guardian_v2/sentinel.py<br/>15秒零额度本地哨兵"] -->|无干扰轮询| LAB
    S -->|检测到满仓弹窗| IPC["mumu_ipc.py + fast_sell.py<br/>10秒长按拖底清仓 + 双门禁"]
    IPC -->|清仓并自动回本| GAME
    S -->|满绊/倒柱/助战超时唤醒| U
```

---

## 智能体提示词库（核心资产）

本项目把实机跑通的无人值守协作范式沉淀为 4 份结构化提示词，存放在 [`prompts/`](prompts/) 目录，可直接喂给 Antigravity、Codex 或其他带工具调用能力的智能体使用：

| 文件 | 用途 |
|---|---|
| [`prompts/01_unattended_raid_orchestrator.md`](prompts/01_unattended_raid_orchestrator.md) | **终章柱子战无人值守总控 Prompt**：120 小恩 1 拖 5 策略、红线约束、哨兵唤醒处置流程、狂柱→弓柱切换与奥伯龙兜底规则 |
| [`prompts/02_trait_team_builder.md`](prompts/02_trait_team_builder.md) | **户口礼装 + 增伤/强解自动配队 Prompt**：Cost 预算（含帕拉丁玛修 16C）、低绊长跑排序、强解留位与 Chaldea 元数据筛选 |
| [`prompts/03_max_bond_and_dreamfire.md`](prompts/03_max_bond_and_dreamfire.md) | **满羁绊换人与 BBC 原生梦火协同 Prompt**：白名单自动拉满梦火、满 15 绊玛修勾忽略、同户口对位换人SOP |
| [`prompts/04_fast_exp_sell_and_redlines.md`](prompts/04_fast_exp_sell_and_redlines.md) | **MuMu IPC 极速卖种火与双门禁护栏 Prompt**：连续触摸流校准、稀有魔力棱镜 = 0 校验与异常回退 |

---

## 目录结构

```text
FGO-Guardian/
├── guardian_v2/            # 核心 v2 模块
│   ├── bbc_ctl.py          #   BBC 隔离副本控制（加载配置/启停/分槽位梦火与忽略满绊）
│   ├── bbc_compiler.py     #   配队编译与 BBC 红线净化输出
│   ├── box_db.py           #   账号 Box 解析与单调递增羁绊覆写层 (bond_overlay)
│   ├── chaldea_bridge.py   #   Chaldea 数据集与配队匹配桥接
│   ├── codex_brain.py      #   Codex CLI 多空间调度与预算控制
│   ├── config.py           #   策略配置与不可绕过的安全红线校验
│   ├── engine.py           #   确定性状态机与事件闭环引擎
│   ├── events.py           #   通知分类器与运行日志
│   ├── fast_sell.py        #   10 秒 IPC 长按拖底清仓与双门禁视觉校验
│   ├── mumu_ipc.py         #   MuMu external_renderer_ipc.dll 原生渲染与触摸流封装
│   ├── party_editor.py     #   单槽位换阵规划与 Cost 验算
│   ├── patrol.py           #   只读起飞自检与外部巡检接口
│   ├── recovery.py         #   故障自愈模块
│   ├── sell_flow.py        #   清仓门禁状态机抽象
│   ├── sentinel.py         #   15 秒零额度本地守护哨兵（支持 --auto-sell-resume）
│   └── web_ui.py           #   本地 127.0.0.1 可视化配置与只读诊断控制台
├── docs/                   # 脱敏实测报告与复盘记录
│   └── day1_field_report.md
├── prompts/                # 配套 AI 智能体提示词库（可直接复用）
├── tests_v2/               # 完整离线单元与回归测试套件
├── guardian_tk.tcl         # 注入 bbc-lab 副本的轻量 Tk 控制桥
├── setup_lab.py            # 创建/校验 BBchannel 隔离副本（不动原版）
├── bbc.py / device.py      # Windows 窗口枚举、ADB 与截图基础封装
├── v2.py                   # 统一 CLI 入口（ui / preflight / sell-exp / stop 等）
├── ui.bat                  # 一键启动本地 Web 控制台
├── raid_v2.example.json    # 脱敏配置模板（请复制为 raid_v2.json 使用）
└── requirements.txt        # Python 依赖
```

---

## 快速开始

### 1. 环境准备
- Windows 10/11 + Python 3.12+
- **MuMu 模拟器 12**：平板模式固定 **`1280 × 720`（标准 16:9）**，开启 ADB 调试
- **BBchannel (BBC) 64 位**：请从原项目获取并确认能正常连接你的 MuMu 实例
- （可选）通过第三方作者开发的 **[FGO 抓包统计](https://stats.fate-go.top/)** 获取个人账号 Box 快照 `fgo-cn-android-statistics.json`（声明：该工具为其他作者独立作品）
- （可选）Chaldea 客户端（用于提供本地从者阵营 / 性别 / 灵衣等静态特性元数据）
- 支持终端工具与识图的 AI 智能体前端（如 **Antigravity** 或 **Codex CLI**）

### 2. 安装依赖与初始化配置
```powershell
pip install -r requirements.txt
Copy-Item raid_v2.example.json raid_v2.json
```

编辑 `raid_v2.json` 将路径改为你本机的 BBchannel / Chaldea 路径，或直接通过环境变量指定：
```powershell
$env:FGO_BBC_DIR = "C:/BBchannel"
$env:FGO_MUMU_DIR = "C:/Program Files/Netease/MuMuPlayer-12.0"
$env:FGO_CHALDEA_DIR = "C:/chaldea"
$env:FGO_ADB_SERIAL = "127.0.0.1:16416"
```

### 3. 创建 BBchannel 隔离副本与启动工具
```powershell
# 1. 创建隔离副本 runtime/bbc-lab（绝不修改原版 BBchannel）
python setup_lab.py

# 2. 启动本地 Web 控制台编辑柱子预设与红线状态
python v2.py ui

# 3. 单独试跑一次极速卖种火（--dry-run 仅预演不点最终变还）
python v2.py sell-exp --dry-run

# 4. 启动 15 秒零额度本地哨兵（含满仓自动清仓回本续刷）
python -m guardian_v2.sentinel --auto-sell-resume --pillar 狂柱子 --interval 15

# 5. 任意时刻紧急停止
python v2.py stop
```

### 4. 运行离线测试
```powershell
python -m pytest tests_v2 -q
```

---

## 免责声明

- 本项目仅供个人学习 **GUI Agent 编排、Windows IPC/Tk 自动化、安全护栏与多代理协同工程实践** 之用。
- 请遵守游戏用户协议，理性安排游戏时间，因使用自动化工具产生的任何账号或数据风险均由使用者自行承担。
- 开源协议：[MIT License](LICENSE)。
