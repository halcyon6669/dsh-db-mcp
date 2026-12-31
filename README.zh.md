# dsh-db-mcp

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![npm](https://img.shields.io/npm/v/dsh-db-mcp.svg)](https://www.npmjs.com/package/dsh-db-mcp)
[![npm downloads per month](https://img.shields.io/npm/dm/dsh-db-mcp.svg?label=downloads%2Fmonth)](https://www.npmjs.com/package/dsh-db-mcp)
[![npm downloads in total](https://img.shields.io/npm/dt/dsh-db-mcp.svg?label=downloads%20total)](https://www.npmjs.com/package/dsh-db-mcp)

[English](README.md) | 中文

一个 [DSH](https://github.com/deepseek-ai/deepseek-harness) 插件，把你的数据库直接交给智能体。连接只需登记一次，之后直接提问——它在对话里调用 MCP 工具查库，再把答案带回来。

**最省事的那条路，就是你原本已经走过的那条：** 把 DBeaver 里已有的连接导进来，连保存过的口令一起，一个字都不用重打。

## 四件你不用做的事

- **不用重打连接串。** 导入器读取 DBeaver 工作区的 `data-sources.json`，再用 DBeaver 自带的密钥解密 `credentials-config.json`——主机、端口、库名、用户**和已存口令**一次到位。勾选、导入，结束。已经登记过的地址会被标出来，同一个连接不会重复添加。
- **不用配置 DSH。** bundle 只插入一行 Loader 记录；插件自己拉起 Python MCP 服务、自己注册工具——不需要 `dsh-mcp-client` 那一行，不用手改 JSON，不用导环境变量。
- **不用手工准备 Python 环境。** 不用自己建 venv、不用手跑 `pip install`：面板会找解释器、建 `.venv`、装驱动包，入口在 **运行时诊断 → 安装 / 修复依赖**。
- **不用每次从头再来。** 面板会停在上次离开的那个页签，搜索框和没填完的新数据源都还在——位置和草稿存在浏览器里，口令从不写入；结果里的那些行只留在内存中，不写到存储里。

## 一张图看懂

左边是在面板里要做的事，右边是有数据源之后、在对话里发生的事。

![从 DBeaver 连接到对话里拿到答案](https://raw.githubusercontent.com/halcyon6669/dsh-db-mcp/main/asset/usage-guide.zh.png)

## 界面截图

**数据源列表。** 顶部一条健康概览——`MCP 服务正常`、`总连接 6`、`6 正常`，异常的那几条一点就能筛出来；下面是每个数据源一行：引擎徽标、只读／可写开关（打开可写才多出 `DDL`）、目标地址、最近一次探测回来的版本横幅，以及**每次工具调用要用的标识符**，一点即复制。探测失败的那条就地把完整报错摊开，旁边一键复制。九个页签在它上面——**新建数据源** 和 **从 DBeaver 导入** 排在最前，后面依次是接入、运行时诊断、工具、审计日志、**SQL** 与**分享**。底部那张卡片说明哪些会话被限制在哪些数据源上。

![数据源列表](https://raw.githubusercontent.com/halcyon6669/dsh-db-mcp/main/asset/source-list.png)

## 一份数据源，所有 DSH 通用

注册表放在 `~/.dsh/db-mcp/`（`datasources.json` + `secrets.json`，权限 `0600`），不属于某个 profile。所以：

- **桌面端、Web 端装哪个都行，也可以都装**——读的是同一份文件，一处导入，处处可见。
- **同时开多个 DSH 窗口也没问题。** 每个实例起自己的 Python 服务，第一个占住 HTTP 端口，后面的自动顺延到下一个空闲端口，不会因为端口冲突起不来。
- **升级、重装都不用重配。** 数据源、分组、设置、审计日志都保留，只有插件代码被替换。

## 同一个服务，也给你的其它 agent 用

面板把同一个 MCP 服务以 streamable HTTP 暴露出来。**接入其它客户端** 标签会显示地址（`http://127.0.0.1:8765/dsh-db-mcp`），并支持一键写入：

| 客户端 | 写入形式 |
| ------ | -------- |
| VS Code / VS Code Insiders | `mcp.json` 里的 HTTP 条目 |
| Cursor | `~/.cursor/mcp.json` 里的 HTTP 条目 |
| Claude Code | `~/.claude.json` 里的 HTTP 条目 |
| Claude Desktop | `claude_desktop_config.json` 里的 stdio 条目 |
| Codex CLI | `~/.codex/config.toml` 里的 `[mcp_servers.dsh-db-mcp]` |

JetBrains Air 或任何支持 MCP 的客户端，把这个地址填进去同样能用。数据源、只读标记、DDL 开关与审计日志是共享的；工具清单与会话级限制只存在于 DSH 内。[安全](docs/safety.zh.md#哪些规则在-dsh-之外仍然生效) 一页有逐项对照表，[接入其它客户端](docs/clients.zh.md) 讲端点怎么配。

## 不用 DSH

完全没装 DSH 的机器——只有 Cursor、Claude Code、Codex CLI——也能通过随包附带的命令行用同一批数据源：

```sh
npm install -g dsh-db-mcp
dsh-db-mcp setup                       # 找 Python、建 venv、装驱动，并在桌面留一个入口
dsh-db-mcp ui                          # 面板，开在浏览器里，监听回环端口
dsh-db-mcp client-config cursor        # 写 ~/.cursor/mcp.json，保留它原有的其他条目
```

打开 `ui` 打印的链接，在页面里新增或导入数据源、点一下 **测试**，再回来跑 `client-config`。数据源的所有事情——新增、导入、编辑、删除、测试、以及每一次权限变更——都在那个页面里做，这样规则只有一份；过去和它们重叠的那几个命令已经去掉，终端对它们只会说 `unknown command: <词>` 并退出 2。剩下的是 `setup`、`ui`、`mcp`、`client-config` 和 `help`，动的是面板用的同一份 `~/.dsh/db-mcp` 文件，所以一台机器上想用面板、命令行或两者都用都行，不需要迁移任何东西。密码在页面里输入，从不作为命令行参数；页面里每一次放宽权限都要手输确认词。`ui` 就是把同一个面板从包里起来、后面没有 DSH：它打印一个十分钟内有效的启动链接，而只有 DSH 智能体在场才有意义的那些控件，页面里没有，服务端也会拒绝。[docs/cli.zh.md](docs/cli.zh.md) 是完整的一页，包括升级或卸载之后启动器去哪里找这个包。

## 运行要求

| | 要求 |
| --- | --- |
| DSH | `>= 0.2.0-rc.2`（写在 `engines.dsh` 里） |
| Node.js | 用 DSH 自带的运行时（24.x）。插件只在**进程内 SQLite 探测**里用到 `node:sqlite`（需 **22.5+**）；拿不到就改用 Python 驱动，面板会如实说明 |
| Python | 自带服务需要 **3.10 及以上**（`mcp`、`psycopg`、`oracledb`、`pydantic` 都要求 3.10+；实测 3.13）。venv 由面板创建，你只需要 `PATH` 里有一个解释器，或在插件配置里指定 `pythonPath` |
| 数据库驱动 | 由面板装进那个 venv：`mcp`、`psycopg[binary]`、`py-opengauss`、`PyMySQL`、`oracledb`、`cryptography`。SQLite 不需要额外驱动 |
| 系统 | Windows / macOS / Linux。venv 路径（`.venv/Scripts/python.exe` 与 `.venv/bin/python`）和 DBeaver 工作区位置都按平台自动探测 |

## 运行

```sh
dsh plugin --profile desktop add dsh-db-mcp   # 桌面端
dsh plugin --profile web add dsh-db-mcp       # Web 端
```

`--profile` 指定装进哪个 profile（随 DSH 提供的是 `desktop` 与 `web`，其它名字首次使用时自动创建）。卸载用
`dsh plugin --profile desktop remove dsh-db-mcp`。

然后：

1. 侧栏 → **数据源**。
2. **从 DBeaver 导入** → 勾选连接 → **导入所选**。
3. 问智能体一句：*「我的 Chinook 库里有哪些表？」*

如果某条连接在 DBeaver 里没保存口令，卡片会显示**无密码**；打开该数据源补一次即可——口令只写进 `secrets.json`，不会再回到页面上。

想从零开始也行：**新建数据源**里粘一条连接串（`postgresql://user:pw@host:5432/db`、JDBC URL、Oracle TNS 描述符或 `.db` 路径），表单会自动填好；保存旁边的**测试**按钮会先真的登录一次，再让你保存。

## 智能体拿到的工具

| 工具 | 作用 |
| ---- | ---- |
| `mcp__db__list_datasources` | 已登记的数据源：id、类型、目标、是否只读 |
| `mcp__db__list_tables` | 某个源里的表与视图，覆盖该账号能读到的所有 schema |
| `mcp__db__describe_table` | 列、类型、可空、主键，外加索引、注释与行数估计 |
| `mcp__db__sample_rows` | 取几行样本 |
| `mcp__db__execute_sql` | 执行一条语句——查询，或在允许写入时执行写入 |
| `mcp__db__execute_sql_many` | 同一条语句在多个源上各跑一次：每个源一份结果，再加一张合并表 |
| `mcp__db__explain_query` | 执行计划 |
| `mcp__db__get_ddl` | `CREATE TABLE` 语句 |
| `mcp__db__test_connection` | 真实登录 + `select 1`，回报服务器/用户/schema |
| `mcp__db__session_scope` | 把本会话限制在部分数据源，或解除限制 |

`datasource` 在配置了一条以上数据源时是必填的：现在已经没有「默认数据源」，没写就不会猜，而是拒绝这次调用，让 AI 问你用哪个。只有一条数据源时可以省略。查询大多发生在**对话里**：目录和行数据都在那边读、那边答，面板负责管理连接。唯一让你自己写语句的地方是 **SQL** 标签，而它刻意只是一页、不是一个控制台：你勾选它可以碰的数据源，语句只走一条路由，路由把它交给 `execute_sql_many`——智能体用的同一个工具。所以写开关、行数上限和审计照旧生效；会改数据、又跑在多个源上的语句，在你确认「这些源之间没有事务」之前一律拒绝——因为没有：一个分片提交、另一个拒绝时，提交的那一半就留下了，结果里会标 `partial`。**工具**标签可以把用不上的那几个关掉——少点干扰，模型上下文里的工具列表也更短。同一个标签还能选**结果里的长文本**怎么呈现：`自动` 保留超过 200 字符的单元格头尾各 50 字符，`完整` 原样返回。行数据不会丢弃，只是模型看到的文本有上限。


## 安全

- **默认只读**，三道互相独立的闸门：数据源列表标题行上的全局写开关 + 单源标记 + 单独的 DDL 开关，全部打开才允许写入。
- **可写的数据源可以写登录能看到的每一个模式。** 边界就是数据库本身：一个登录被授予了哪个模式，就能写哪个模式。读取不受限制。拦截发生在 Python 服务里，面板、智能体和 HTTP 接口一视同仁。
- **DDL 需要显式开启。** `create`、`alter`、`drop`、`truncate`、`rename`、`grant`、`revoke` 在数据源的 DDL 开关打开之前一律拒绝；`insert`、`update`、`delete` 不受影响。
- **口令不出本机，且加密落盘——除非你把它导出去。** `secrets.json` 里每个数据源存的是 AES-256-GCM 信封，密钥在旁边的 `secret.key`（`0600`），Python 子进程拿到的也只是很短的环境变量白名单，而不是整个 DSH 环境。任何接口都不返回口令，*除非你要求*：*分享* 页的 **导出列表** 写出的数据源包里，每条都带着它已存的口令，明文，所以那个文件得按口令对待。别处不会要求——这个标志是每次请求单独传的、永远不是默认值，而且导出是个按钮不是工具，智能体够不到它。
- **每次工具调用都有审计**，写入 `logs/audit.jsonl`——工具、数据源、耗时、行数、SQL；结果行永不记录。
- **有一页会跑你自己写的语句，但它照样受上面每一道闸门约束。** **SQL** 标签是「面板替你拼语句」的例外：你粘一条语句、勾上它可以跑的数据源，页面背后那一条路由把它交给 `execute_sql_many`——智能体用的同一个工具，同样的开关、行数上限和审计。这里不是第二条更松的 SQL 通路。结构浏览只转发 `list_tables` 与 `describe_table`。

## 文档

| 文档 | 内容 |
| ---- | ---- |
| [CHANGELOG.md](CHANGELOG.md) | 每个版本改了什么 —— 一版一段、带日期，外加 `main` 上还没来得及发布的部分 |
| [docs/guide.zh.md](docs/guide.zh.md) | 面板操作：安装、连接串、导入、分组、结构浏览、九个标签与分享数据源列表（中文） |
| [docs/safety.zh.md](docs/safety.zh.md) | 三道闸门、DDL 开关、外部客户端仍受哪些约束，以及导出的清单里有什么（中文） |
| [docs/clients.zh.md](docs/clients.zh.md) | HTTP 端点、接入其它客户端、工具清单（中文） |
| [docs/cli.zh.md](docs/cli.zh.md) | `dsh-db-mcp` 命令行——`setup`、`ui`、`mcp`、`client-config`——以及 `ui` 打开的那张管理页，数据源都在那里管（中文） |
| [docs/runtime.zh.md](docs/runtime.zh.md) | 运行时目录、Python 依赖、Docker 测试库、排错（中文） |
| [docs/reference.md](docs/reference.md) | HTTP 接口、工具契约、注册表与设置文件、插件配置（英文） |
| [docs/development.md](docs/development.md) | 目录结构、热重载、测试套件、发布流程（英文） |
| [docs/design-notes.md](docs/design-notes.md) | 设计说明（中文）：架构、数据模型、三道闸门与插件配置的现状规格，以及每个决定的理由 |
| [docs/architecture.drawio](docs/architecture.drawio) | 三页图：文件结构、代码调用、运行时架构 |

## 许可

Apache License 2.0 —— 见 [LICENSE](LICENSE)。
