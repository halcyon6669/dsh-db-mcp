[English](clients.md) | 中文

# 接入其它客户端

Python 服务是一个标准 MCP 服务，DSH 只是它的一个客户端。这一页讲第二个客户端。

外部客户端能做什么、不能做什么，见 [safety.zh.md](safety.zh.md#哪些规则在-dsh-之外仍然生效) 里的表格。

## 接入其它客户端

Python 服务是标准 MCP stdio 服务，DSH 只是它的一个客户端。面板里的 **接入其它客户端** 标签会展示可用的连接地址，并替你把配置写进对方的配置文件。

默认地址是 `http://127.0.0.1:8765/dsh-db-mcp`，随插件启动；端口可在该标签里改，地址带复制按钮。如果 Windows 拒绝首选端口，服务会自动换到下一个可用端口，标签里显示实际地址。

**它只监听回环地址，而且没有鉴权。** 绑定地址写死为 `127.0.0.1`——启动动作只接受端口，不接受 host——所以别的机器连不上。但在本机上，任何能开 TCP 连接的进程都能调用 Python 服务发布的所有工具，包括 `execute_sql`。这就是本设计假定的信任边界，也正因如此，面板自己的请求才不需要 token。因此：不写数据时把全局写入开关关着，没有外部客户端连着时就在该标签里把端点停掉。只读标记与 DDL 开关对从这里进来的调用照样生效，因为两者都在 Python 服务里强制执行。

每个客户端一行有两个按钮——**写入 stdio** 和 **写入 HTTP**——由你选择传输方式，面板不再替你猜：

| 客户端 | 文件 | 配置段 |
| --- | --- | --- |
| Visual Studio Code | `%USERPROFILE%\.copilot\mcp-config.json`（或 `$COPILOT_HOME`） | `mcpServers` |
| Cursor | `~/.cursor/mcp.json` | `mcpServers` |
| JetBrains Air | `~/.jetbrains/mcp/mcp.json` | `mcpServers` |
| Claude Code | `~/.claude.json` | `mcpServers` |
| Claude Desktop | `%APPDATA%\Claude\claude_desktop_config.json` | `mcpServers` |
| Codex CLI | `~/.codex/config.toml` | `[mcp_servers.dsh-db-mcp]` |

VS Code 1.147 起把 MCP 配置交给 Copilot harness，它直接读上面那个 Copilot CLI 的文件；VS Code 的两个渠道共用这一份，所以只保留一行。旧的按 profile 存放的 `mcp.json` 是已弃用的目的地：写在那里的条目仍能通过编辑器转发工作，但 VS Code 会给它挂一条 **Migrate MCP Server** 横幅，所以本插件不再写它——并且写 Copilot 文件时会顺手删掉那些旧文件里残留的 `dsh-db-mcp` 条目，避免同一个服务被注册两次。旧文件里的其它条目保持不动。

**写入 stdio** 写入 `command` / `args` / `env` 条目（python + `server/main.py`），把本服务作为子进程启动，不需要监听端口，HTTP 端点停掉也能用。**写入 HTTP** 写入共享端点地址，需要先启动该端点——没启动时会报错并给出提示。两种方式写进同一个文件时会互相替换，已配置标签会显示当前是哪一种（`stdio` 按缩写惯例保持小写，`HTTP` 大写）。已配置的含义是「这条指向**正在运行的这份运行时**」：文件里指向另一个目录的条目（旧安装、临时路径）会显示成「指向其它运行目录」，因为那个客户端启动的是别的东西。所有客户端读同一份 `datasources.json`、`secrets.json` 与 `settings.json`；数据源和面板开关都是每次调用现读，所以在面板里改完，正在跑的客户端下一次调用就生效，不需要重启任何进程。

Copilot 那份文件收的是 portable 形状，所以条目会带 `type` 与 `tools: ["*"]`；其它 JSON 客户端写的是不带这两项的裸条目。

命令行走同一份代码写同样的文件，只有一点是故意不同的：`dsh-db-mcp client-config` 让条目指向运行目录里的一个 `node` 启动器，而不是这个包的 Python 路径，这样条目在升级、卸载和切换 Node 版本之后仍然有效——那边没有 DSH 来替你重写它。[cli.zh.md](cli.zh.md#写进去的条目启动的是什么) 讲了它怎么解析、以及为什么拒绝 npx 缓存路径。

**没装 DSH 的机器上，请用页面，而不是这一页的 HTTP 方式。**
[`dsh-db-mcp ui`](cli.zh.md#管理页) 把这个同样的面板从包里起来，后面没有插件：它写的是
同一批文件，只提供走启动器的 stdio 条目（这里没有常驻进程来托管上面那个端点），并且拒绝
那三个属于插件的设置字段。先在页面里把数据源加好、测通——把客户端指向一个没人打开过的
数据源，是这里最常见的错法。

![没有 DSH 时的接入客户端页](../asset/ui-clients.png)

面板只列出「这个平台上确实有配置文件」的客户端，所以在 Linux 上不会出现 Claude Desktop。

只有一样东西是 DSH 专属、这些客户端拿不到：会话级访问限制（它依赖 DSH 的会话 id）。审计日志曾经也在这一列，现在不是了：不管走哪种传输，外部客户端最后都落在面板读的那份 `logs/audit.jsonl` 里——HTTP 子进程自己记录调用，外部客户端按面板打印的条目自己拉起的 stdio 进程也自己记（那条配置的 `env` 里就带着 `DB_MCP_AUDIT=1`，正是为此）。外部调用会带上 MCP 握手里的客户端名，所以日志照样回答得了「这条语句是哪个程序跑的」。只读限制也照旧生效，因为它写在 Python 里。

旧版写出的、或手写的 `python server/main.py` 条目没有这个变量，**不会**记审计——Python 子进程只在 `DB_MCP_AUDIT=1` 时才写。重新点一次 **写入 stdio**（或运行 `dsh-db-mcp client-config`）替换掉这种条目即可。CLI 的 `mcp` 子命令会在子进程里自己设置该变量，不依赖客户端配置里写没写。

面板里的开关同样能到这些客户端，而且不用重启。`allowWrite`、文本策略和行数默认值都由即将执行语句的那个 Python 进程从 `settings.json` 现读，所以早就在跑的客户端下一次调用就看到新值——包括 DSH 从没启动、因而也没法替换的那个。

**工具** 标签里有一张 **AI 可用的工具** 卡片：一个工具一行、带开关。把开关关掉，插件就不再把它发布给模型，模型完全看不到它；Python 服务本身仍然通过 stdio/HTTP 提供这些工具，所以这个开关收窄的是 DSH 智能体的工具列表，而不是数据库的能力。`mcp__db__session_scope` 不在列表里：关掉它会让已经有范围限制的会话没法再解除限制。

其中两行右侧带一个小数字框：`sample_rows` 与 `execute_sql`，表示模型没指定行数时的默认值（出厂 `20` 与 `200`，上限 `200` 与 `2000`）。模型仍然可以按上限之内要更大的数字，所以这是默认值而不是硬限制——硬上限在 Python 服务里（`DB_MCP_MAX_ROWS_HARD`）。

想自己跑服务时，`server/main.py` 支持 `--stdio`（默认）、`--http`、`--sse`、`--host`、`--port`、`--path`（streamable-HTTP 路径，默认 `/dsh-db-mcp`），也认 `DB_MCP_TRANSPORT`、`DB_MCP_HOST`、`DB_MCP_PORT`、`DB_MCP_PATH`。
