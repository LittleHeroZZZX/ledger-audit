# Ledger Audit — 个人多源账本自动对账套件

> **标准化账单采集 × 100% 硬编码确定性对账 × 仅不平时触发 AI Agent 调查**

一套面向 macOS + **钱迹（Qianji）** 用户的纯本地、零误写风险个人账本自动校验工具。
日常完全由**确定性硬编码规则**自动核对总账余额与逐笔明细；只有当账本真正出现未平账差异时，才唤醒 AI Agent 交叉排查上下文、定位漏记/错账户/重复记账，并生成安全的 `dry-run` 修正草稿。

---

## 🤖 最快上手：直接交给你的 AI 编程助手一键配置

如果你正在使用 **Antigravity / Claude Code / Cursor / Codex** 等 AI 助手，克隆仓库后，直接把下面这段话发给它即可：

```text
请阅读本仓库的 README.md 和 AI_SETUP.md，按步骤帮我完成整套账本对账工具的本地配置：
1. 创建虚拟环境并安装 qianji-cli 与 ledger-audit；
2. 运行 ledger-audit discover 检测我的钱迹账户和 Apple Mail 账单，生成本地 config/accounts.json（确认不被 git 追踪）；
3. 跑通第一次全量对账，展示总账余额勾稽与明细差异报告；
4. 帮我配置好每天 16:00 的自动巡检定时任务（平时硬编码校验，仅发现未平账异常时才由 Agent 介入调查，且绝不自动改账）。
```

AI 会自动读取 [AI_SETUP.md](AI_SETUP.md) 中的完整 Runbook，一步步带你完成权限确认、账户映射、首次对账和定时任务配置。

---

## ✨ 核心特性

- **多数据源可插拔适配器（`ledger_audit/adapters/`）**
  - **`qianji`（每日/实时）**：默认通过 `qianji-cli` 增量缓存读取最新云端账单与云端实时余额，离线自动回退 Mac 版钱迹本地 SQLite（`qianjiapp.db`）只读解析。
  - **`cmb_mail`（每日自动）**：只读 Apple Mail（`~/Library/Mail/V10`），同步前可自动触发 Mail 收信，完整解析 **招行信用卡电子账单（月结单）**、**每日信用管家**（含可用额度反推真实欠款）和 **一卡通账户变动通知**（含实时储蓄卡余额）。
  - **`alipay`（每周/邮件附件或收件箱）**：支持 `alipay-mail --fetch` 直接从 Apple Mail 提取并解密支付宝加密 ZIP，自动跳过余额宝自动转入和每日几分钱收益；同时作为**跨渠道增强源**，自动为招行信用卡账单还原真实商品名称。
  - **`wechat`（每周/邮件下载链接或收件箱）**：支持 `wechat-mail --fetch` 自动解析微信支付邮件中的下载链接、解密并纯标准库解析 `.xlsx`（含 Excel 序列日期）与 `.csv`。
- **总账余额勾稽 + 7 轮硬编码明细对账（Zero-LLM）**
  - **总账余额核验**：用招行邮件里的真实余额/可用额度，自动扣除基准日之后的钱迹净变动，算出**同日钱迹推算余额**并与银行真实余额精确到分比对。
  - **7 轮确定性匹配**：精确匹配 → 日期容差（默认 3 天）→ 拆分记账匹配 → **疑似记错账户检测**（跨全账户搜索）→ **全额退货自抵消** → **满减/优惠金额偏差识别** → **账单日跨期入账识别**。
  - **持久化决策库（`resolutions`）+ 忽略规则（`config/rules.json`）**：每条差异生成稳定 12 位 `issue_id` 指纹，已忽略/已解决条目永久静默，不重复告警。
- **零误写风险设计**
  - 校验引擎和定时任务全程只读，只生成不带 `--confirm` 的 `qianji-cli` `dry-run` 修正命令草稿；
  - 个人账户配置（`config/accounts.json`）、本地数据库（`state/ledger.db`）、账单原件（`inbox/`）和报告（`reports/`）全部默认写入 `.gitignore`，绝不上传云端。

---

## 🏗️ 系统架构

```mermaid
flowchart TD
    subgraph A["① 可插拔采集适配器层"]
        A1["Qianji (每日/云端+本地回退)"]
        A2["招行邮件 (每日自动收信)"]
        A3["支付宝 CSV/ZIP (每周 + 商品名补全)"]
        A4["微信支付 XLSX/CSV (每周/邮件链接)"]
    end

    subgraph B["② 本地统一事实库 (state/ledger.db)"]
        B1["transactions · statement_cycles · balance_snapshots"]
        B2["sync_watermarks · resolutions · audit_runs"]
    end

    subgraph C["③ 硬编码确定性校验引擎 (Zero-LLM)"]
        C1["总账同日余额勾稽 + 7 轮明细匹配 + 规则静默"]
        C2{"open_anomalies > 0 ?"}
    end

    subgraph D["④ 定时任务与交付"]
        D1["ALL_CLEAR: 零 AI 调查，安静结束"]
        D2["NEEDS_INVESTIGATION: Agent 调 context 查因 + 输出 dry-run 草稿"]
        D3["交互式 HTML 仪表盘 + 每日 Markdown 简报"]
    end

    A1 & A2 & A3 & A4 --> B1 & B2 --> C1 --> C2
    C2 -- "否" --> D1 --> D3
    C2 -- "是" --> D2 --> D3
```

---

## 🚀 手动快速开始（macOS）

### 1. 环境准备
- macOS（开启 Apple Mail 接收招行/支付宝/微信邮件；终端需授权「完全磁盘访问权限」以便只读访问 Apple Mail 与 Mac 版钱迹）
- Python 3.9+（推荐 [`uv`](https://docs.astral.sh/uv/)）

```bash
git clone https://github.com/LittleHeroZZZX/ledger-audit.git
cd ledger-audit

uv venv .venv
uv pip install --python .venv/bin/python git+https://github.com/Juns-g/qianji-cli
uv pip install --python .venv/bin/python --no-deps -e .
```

> 如果你的 Mac 已登录官方钱迹 App（iOS/macOS 版），`qianji-cli` 会自动复用本地 `plist` 登录态；否则运行 `.venv/bin/qianji login` 登录。

### 2. 自动探测并生成本地配置
```bash
# 查看探测到的钱迹资产与 Apple Mail 招行/支付宝/微信账单
.venv/bin/ledger-audit discover

# 自动生成 config/accounts.json（已被 .gitignore 忽略）
.venv/bin/ledger-audit init
```
也可以手动复制 [config/accounts.example.json](config/accounts.example.json) 为 `config/accounts.json` 并填入你的钱迹 `asset_id` 和银行卡尾号。

### 3. 运行对账并打开交互式仪表盘
```bash
# 同步每日数据源（钱迹 + 招行邮件）并运行硬编码校验
.venv/bin/ledger-audit check --sync

# 打开交互式 HTML 仪表盘
open reports/latest_dashboard.html
```

---

## 🧰 常用 CLI 命令

```bash
# 环境探测与初始化
ledger-audit discover [--json]            # 只读探测本机钱迹资产与邮箱账单
ledger-audit init [--force]               # 自动生成本地 config/accounts.json

# 数据同步与状态
ledger-audit sync --cadence daily|weekly|all
ledger-audit status                       # 查看各适配器覆盖日期、新鲜度与最近巡检记录
ledger-audit cycles                       # 查看全部已解析的信用卡月结单周期

# 硬编码对账与异常调查
ledger-audit check [--sync] [--cycle 2026-12] [--from YYYY-MM-DD --to YYYY-MM-DD] [--json]
ledger-audit context --date YYYY-MM-DD [--days 3] [--amount 100]  # 跨全账户上下文查询
ledger-audit resolve <issue_id> --action ignore|fixed|explained --reason "原因"
ledger-audit resolutions                  # 查看所有已静默/已解决记录

# 支付宝 & 微信支付账单导入
ledger-audit alipay-mail --fetch          # 从 Apple Mail 提取并解密支付宝 ZIP 账单
ledger-audit wechat-mail --fetch          # 从 Apple Mail 链接下载并解密微信 XLSX/ZIP 账单
ledger-audit keychain status              # 管理 macOS 本地钥匙串凭据（可选）
```

---

## 📁 项目结构

```text
├── AI_SETUP.md                   # 写给 AI Agent 的一键配置 Runbook
├── config/
│   ├── accounts.example.json     # 脱敏账户配置模板（复制或 init 生成 accounts.json）
│   └── rules.json                # 硬编码容差与自动忽略规则
├── ledger_audit/
│   ├── models.py                 # 统一交易 / 余额快照 / 差异指纹模型
│   ├── store.py                  # SQLite 持久化事实库与决策库
│   ├── keychain.py               # macOS Login Keychain 凭据管理
│   ├── adapters/                 # qianji / cmb_mail / alipay / wechat 可插拔适配器
│   ├── engine/                   # 总账勾稽 / 7轮确定性对账 / 跨渠道补全 / dry-run 修复草稿
│   ├── reporters/                # 交互式 HTML 仪表盘 / Markdown 每日简报
│   └── cli.py                    # 统一命令行入口
└── tests/
    └── test_ledger_audit.py      # 确定性解析与对账单元测试
```

---

## ⚠️ 隐私与免责声明
- 本项目与钱迹、招商银行、支付宝、微信支付均无官方关联。
- 钱迹云端读取依赖第三方开源项目 [`Juns-g/qianji-cli`](https://github.com/Juns-g/qianji-cli)（也可在 `config/accounts.json` 中将 `qianji.source` 设为 `"db"` 改为纯离线只读本地 `qianjiapp.db`，零云端请求风险）。
- 所有金融账单仅在你的本机处理；发布前请务必确认 `git status` 中不包含 `config/accounts.json`、`state/`、`inbox/`、`reports/` 等个人数据文件。

## License
MIT
