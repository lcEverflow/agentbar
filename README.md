# AgentBar

AgentBar 是 macOS 菜单栏额度监控工具。它可以同时查看默认 Codex 账号和多个独立的 ChatGPT 账号，逐个显示短周期和周额度、重置时间以及所选 `limitId` 的额度。打开菜单可查看所有账号，或把其中一个账号固定在菜单栏图标上。

## 安装

需要 macOS 和已安装的 [Codex CLI](https://developers.openai.com/codex/cli)。从 Releases 下载 DMG，将 AgentBar 拖入「应用程序」。也可以使用源码运行。

```bash
uv sync --locked
uv run agentbar run
```

源码安装可以运行 `bash scripts/install-launch-agent.sh` 设置开机启动，随后用 `bash scripts/agentbar-restart.sh` 重启，或用 `bash scripts/uninstall-launch-agent.sh` 取消自启。构建本机架构的安装包可运行 `bash scripts/build-dmg.sh`，输出位于 `dist/`。构建需要 Homebrew framework Python 3.13。

## 添加 Codex 账号

1. 点击菜单栏的 AgentBar 图标，选择「管理 Codex 账号」。
2. 已在本机登录的 Codex 可直接启用「默认账号」。如需添加其他账号，在「独立 Codex 账号」输入名称并点击「添加账号」。
3. 点击该账号的「复制登录命令」，在终端运行，并在浏览器登录对应的 ChatGPT 账号。如果浏览器已登录另一个账号，请在登录过程中切换账号。
4. 回到额度面板刷新该账号。默认显示账户通用窗口，如需查看模型专属额度，可在对应账号中选择接口返回的 `limitId`。

独立账号使用专属 `CODEX_HOME`。目录位于 `~/.agentbar/codex-accounts/`（如使用自定义状态目录，则在该目录下），权限为 `0700`。登录由 Codex CLI 完成，凭据也由 CLI 保管。AgentBar 的配置只记录显示名称、启用状态及可选的 `limitId`。移除账号配置会停止查询并移除显示项，登录目录会保留。若要退出独立账号，请先将该账号登录命令末尾的 `login` 换成 `logout` 并执行。

## 额度来源与刷新

- **Codex** 通过官方 `codex app-server` 调用 `account/read` 和 `account/rateLimits/read`。[App Server](https://developers.openai.com/codex/app-server) 的接口会随 CLI 版本演进（experimental）。缺少订阅登录、API Key 登录、查询失败或接口不返回额度时，面板会显示原因。刷新暂时失败时会保留上次成功的数值并标记错误，旧数据也标记为过期。
- **Claude Code** 使用 `claude auth status --json` 查看登录状态。有安装 `ccusage` 时可以补充本机使用成本。[Anthropic 凭据使用说明](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use)
- **MyToken / Tokenverse** 支持手动填写或从浏览器导入企业 Cookie。原生「额度来源设置」也支持 Chrome 登录。

默认在启动、保存涉及额度来源的改动、或点击刷新时查询。可在额度设置中开启定时刷新。Web 面板默认只监听本机，账号、登录命令和凭据设置只允许本机直连访问。

## 命令行

```bash
uv run agentbar run --headless   # 启动 Web 额度面板
uv run agentbar open             # 在浏览器打开额度面板
uv run agentbar status           # 查看各来源额度摘要
uv run agentbar status --json    # 查看窗口明细和来源 ID
uv run agentbar refresh          # 刷新全部已启用来源
uv run agentbar refresh codex    # 刷新默认 Codex 账号
```

可用全局参数 `--state-dir` 或环境变量 `AGENTBAR_STATE_DIR` 指定数据目录。升级会保留已有额度设置，旧任务及日志文件也留在原数据目录。0.11 起，应用只提供额度监控，原任务提交、恢复与调度功能已移除。
