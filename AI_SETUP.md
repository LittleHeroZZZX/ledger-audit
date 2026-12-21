# AI Agent 一键配置指南（`AI_SETUP.md`）

本文档专门写给 **AI 编程助手**（Antigravity、Claude Code、Cursor、Codex 等）阅读。当用户要求你「按本仓库配置整套账本自动对账与定时巡检任务」时，请严格按以下 6 步依次执行。

> **安全红线（AI 必须遵守）**
> 1. 永远不要把用户的真实 `config/accounts.json`、`state/`、`inbox/`、`reports/` 提交到 Git（均已在 `.gitignore` 中）。
> 2. 所有自动巡检与校验必须是**纯只读**的；遇到不平账时，**只输出 `qianji-cli` 的 `dry-run` 修正草稿（绝不带 `--confirm`）**，任何修改钱迹云端账本的操作都必须经用户当面确认。
> 3. 永远不要尝试绕过 macOS TCC 隐私权限、网站反爬/验证码，或暴力破解加密账单 ZIP 密码。

---

## Step 1：检查运行环境与依赖

运行以下命令创建虚拟环境并安装 `qianji-cli`（用于只读读取钱迹云端实时账单与余额）和本项目可执行入口：

```bash
# 确认 Python >= 3.9（推荐 uv，若无 uv 可改用 python3 -m venv + pip）
uv venv .venv
uv pip install --python .venv/bin/python git+https://github.com/Juns-g/qianji-cli

# 创建 .venv/bin/ledger-audit 入口（或 pip install -e .）
cat > .venv/bin/ledger-audit <<EOF
#!/usr/bin/env bash
exec "$(pwd)/.venv/bin/python" -m ledger_audit.cli "\$@"
EOF
chmod +x .venv/bin/ledger-audit
```

验证安装与单测：
```bash
.venv/bin/python -m unittest discover -s tests -v
```

---

## Step 2：检查 macOS 权限与钱迹登录态

1. **检查钱迹登录态**：
   ```bash
   .venv/bin/qianji status
   ```
   - 如果输出 `已登录（凭证来源：plist）`：说明已直接复用 Mac 版钱迹 App 登录态，无需输入密码。
   - 如果报 `PermissionError`（读取 `~/Library/Containers/com.mutangtech.qianji.fltios/...` 被 macOS TCC 拦截）或后续读取 Apple Mail `~/Library/Mail/V10` 报 `Operation not permitted`：
     - 提示用户前往 **macOS 系统设置 → 隐私与安全性 → 完全磁盘访问权限（Full Disk Access）**，勾选当前终端 / AI 客户端并重启后继续。
   - 如果用户没有安装 Mac 版钱迹，可让用户在其自己终端运行 `.venv/bin/qianji login` 登录（**不要**让用户在聊天框粘贴明文密码）。

---

## Step 3：自动探测环境并生成 `config/accounts.json`

执行内置探测命令（纯只读）：
```bash
.venv/bin/ledger-audit discover --json
```
该命令会一次性返回：
- 用户钱迹中所有未隐藏资产的 `id`、`name`、`bank`、`type`、`statedate`
- Apple Mail 中识别到的招行信用卡尾号、招行一卡通尾号、月结单期数
- Apple Mail 中的支付宝/微信支付账单邮件数量

然后执行一键初始化生成本地配置（自动写入被 `.gitignore` 忽略的 `config/accounts.json`）：
```bash
.venv/bin/ledger-audit init
```
生成后请向用户确认：
- 映射的钱迹账户名与银行卡尾号是否正确（例如多张招行储蓄卡时，确认 `debit_<尾号>` 对应哪一张钱迹卡）。
- 如需手动微调，直接编辑 `config/accounts.json`。

---

## Step 4：首次全量同步与硬编码对账验证

```bash
.venv/bin/ledger-audit check --sync
```
验证：
1. 终端输出 `总账余额勾稽`（招行信用卡与一卡通真实余额 vs 钱迹同日推算余额）和各区块明细差异。
2. 生成交互式仪表盘 `reports/latest_dashboard.html`、每日简报 `reports/daily/<YYYY-MM-DD>.md` 和结构化结果 `reports/latest_audit.json`。
3. 如果用户手头已发送支付宝/微信加密 ZIP 账单到 Apple Mail，可按需运行：
   ```bash
   .venv/bin/ledger-audit alipay-mail --fetch   # 交互输入支付宝 6 位解压码
   .venv/bin/ledger-audit wechat-mail --fetch   # 交互输入微信 6 位解压码
   ```
   导入后将 `config/accounts.json` 中对应的 `alipay` / `wechat` 适配器及账户 `enabled` 设为 `true`，再跑一次 `.venv/bin/ledger-audit check`。

---

## Step 5：配置「每日硬编码校验 + 异常触发 Agent 调查」定时任务

询问用户期望的每日触发时间（**推荐每天 16:00 本地时间**，因为招行「每日信用管家」邮件通常在每日 15:30 前后送达）。

### 方式 A：如果你运行在 Antigravity 中（推荐）
按照 Antigravity 的 `automation` 规范创建 Scheduled Automation（`sidecar-id: daily-ledger-audit`，`CRON_TZ=Asia/Shanghai 0 16 * * *`），Prompt 核心逻辑如下（将 `<REPO_PATH>` 替换为当前仓库绝对路径）：

```text
Run the daily hardcoded ledger audit for <REPO_PATH>:
1. Execute `<REPO_PATH>/.venv/bin/ledger-audit check --sync --json` to sync daily adapters (Qianji + Apple Mail CMB emails) and run the hardcoded deterministic reconciliation engine.
2. Inspect the JSON output:
   - If `stale_adapters` is non-empty, note at the top which data source is stale.
   - If `status` is `ALL_CLEAR`, do NOT perform any further investigation; output a brief all-clear summary with the paths to `<REPO_PATH>/reports/latest_dashboard.html` and the daily brief.
   - If `status` is `NEEDS_INVESTIGATION` (`total_open_anomalies > 0`), investigate ONLY the items listed in `open_issues` using `<REPO_PATH>/.venv/bin/ledger-audit context --date <YYYY-MM-DD> --days 3` to cross-check surrounding records across all accounts.
3. Append a concise `## Agent 异常调查结论` section to today's daily brief (`<REPO_PATH>/reports/daily/<YYYY-MM-DD>.md`) with root-cause attribution per `issue_id` and safe `dry-run` fix command drafts. NEVER pass `--confirm` and NEVER modify Qianji directly.
```

最小权限范围（`agent_permissions`）：
- `workspace_uris`: `["file://<REPO_PATH>"]`
- `access_grants`:
  - `command(<REPO_PATH>/.venv/bin/ledger-audit sync)`
  - `command(<REPO_PATH>/.venv/bin/ledger-audit check)`
  - `command(<REPO_PATH>/.venv/bin/ledger-audit status)`
  - `command(<REPO_PATH>/.venv/bin/ledger-audit context)`
  - `read_file(<REPO_PATH>/reports)`
  - `write_file(<REPO_PATH>/reports)`

### 方式 B：其他环境（macOS `launchd` / `cron`）
如果用户的 AI 客户端不带内置 Cron 调度器，可配置本地 `launchd` plist 每天 16:00 执行：
```bash
<REPO_PATH>/.venv/bin/ledger-audit check --sync --strict-exit
```
仅在退出码为 `2`（存在待处理异常）时发 macOS 桌面通知或唤醒 AI 调查。

---

## Step 6：交付前核验清单
向用户汇报以下结果即完成交付：
- [ ] `unittest` 全部通过
- [ ] `config/accounts.json` 已生成且被 `git status` 忽略
- [ ] 首次 `ledger-audit check --sync` 已跑通并给出 `latest_dashboard.html` 路径
- [ ] 定时任务已创建并引导用户确认启用（不要在未经确认时擅自修改用户的钱迹账本）
