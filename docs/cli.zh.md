[English](cli.md) | 中文

# 命令行：不用 DSH 也能配置和使用

面板是这个包的一个前端，`dsh-db-mcp` 是另一个。两者读写同一个
`$DSH_HOME/db-mcp` 目录，用它同一份 `datasources.json`、`secrets.json` 和
`settings.json`，密码用同样的方式加密——所以一台机器上想用面板、命令行或两者都用
都行，不需要迁移任何数据。

这一页写给**完全没装 DSH** 的机器：Cursor、Claude Code、Codex CLI 之类。外部客户端
能做什么、不能做什么，见 [safety.zh.md](safety.zh.md#哪些规则在-dsh-之外仍然生效)。

## 安装

```sh
npm install -g dsh-db-mcp
dsh-db-mcp setup
```

`setup` 会找一个 Python 3.10+，缺则在 `$DSH_HOME/db-mcp/.venv` 建虚拟环境，把
`server/requirements.txt` 装进去。它会打印选中的解释器和每个驱动的版本；升级之后重跑
一次就能修好 venv。失败时会说清是建 venv 还是 `pip` 那一步的问题。

项目内安装也可以，只要启动器能找到这个包（见[启动器去哪里找包](#启动器去哪里找包)）。

## 命令一览

| 命令 | 作用 |
| --- | --- |
| `setup` | 检测 Python、建 venv、安装依赖 |
| `add` | 添加数据源；没给的字段会逐个提问 |
| `list` | 列出数据源，连同写入和 DDL 状态 |
| `edit <id>` | 修改数据源；逐项提问，回车保留原值 |
| `remove <id>` | 删除数据源及其保存的密码 |
| `import dbeaver` | 列出 DBeaver 连接，按你的选择导入 |
| `test <id>` | 真连一次并把结果报出来 |
| `allow-write on\|off` | 全局写入开关 |
| `read-only <id> on\|off` | 单个数据源的写入锁 |
| `allow-ddl <id> on\|off` | 单个数据源的表结构变更 |
| `audit` | 最近若干次调用，最新在前 |
| `mcp` | 用 stdio 跑 MCP 服务 |
| `ui` | 在浏览器里打开管理页 |
| `client-config <client>` | 写入某个客户端的配置 |
| `help` | 在终端里打印同一份列表 |

Windows 上可执行文件是 npm 前缀下的 `dsh-db-mcp`；如果 shell 看不到全局 bin 目录，
`npx dsh-db-mcp --help` 也能看一眼，但请注意下面关于 npx 的警告。

运行目录取 `--runtime <dir>`，否则 `$DSH_HOME/db-mcp`，否则 `~/.dsh/db-mcp`。这正是
插件用的目录，所以 [runtime.zh.md](runtime.zh.md#运行时目录) 里的文件名和权限原样
适用。

每个子命令只接受表格里写的那些词。多给一个就是用法错误：在打开运行目录之前就以退出码 2
结束，不会新建、修改或删除任何东西，提示里会说明这条命令接受几个位置参数。多出来的那个词
本身不会被回显，因为放错位置的词可能就是口令。

## 添加数据源

`add` 只问参数里没给的东西，所以这两种都行：

```sh
# 一问一答
dsh-db-mcp add

# 一行到底，不提问
dsh-db-mcp add --kind postgres --host 127.0.0.1 --port 5432 \
  --database demo --user demo --name "Demo" --id demo
```

类型有 `sqlite`、`postgres`、`gauss`、`mysql`、`oracle`。`oracle` 要
`--service-name` 或 `--sid`。SQLite 要 `--file`。

**密码永远不作为命令行参数。** 它来自隐藏输入，或来自标准输入：

```sh
printf '%s\n' "$DB_PASSWORD" | dsh-db-mcp add --kind postgres ... --password-stdin
```

两种方式都不会让它出现在 `ps`、shell 历史或终端回显里。它用与面板相同的
AES-256-GCM 信封和 `0600` 权限封进 `secrets.json`；`list` 只报 `stored`，从不打印
明文，这一页的其余部分也不需要把明文取回来。带密码的连接串同理：密码会被摘出来封进
信封，注册表里只留 host、port、database、user。

已经登记过的连接——同样的类型、主机、端口、库和用户——会被拒绝并指出占用它的 id，
所以重复导入不会产生重复条目。

已保存的密码只属于当初输入它的那个连接。`edit` 会先问连接目标；一旦你改了类型、主机、
端口、库或用户，它会删掉已存的口令并提示重新输入，此时直接回车保存的是没有口令的新目标，
而不是把旧口令发给新服务器。同一次 `edit` 里输入的口令才会被保存。

换了连接目标同时会重置权限，因为那些权限是发给旧连接的：数据源变回 `readOnly=true`、
`allowDdl=false`，命令会把这行重置打印出来。用户名也算目标的一部分——另一个账号就是
另一次登录——所以只改 `--user` 同样会重置。面板和独立页面在 `POST /datasources/save`
里做的是同一件事，所以权限不会跟着数据源跑到一个没人验证过的连接上。要在新连接上恢复
写入得走**两步**——`allow-write on` 和 `read-only <id> off`——只打开全局开关的话，
只读源仍然拒绝每一次写入。`allow-ddl <id> on` 是另一件事，而且是可选的：确实需要改表
结构时再打开。命令打印的就是这个顺序。

## 连接测试

`test <id>` 走的是工具真正使用的 Python 驱动做一次真实登录，不是只 ping 一下 TCP：

```
$ dsh-db-mcp test demo
ok  demo  postgres 127.0.0.1:5432/demo  41ms
连接身份 demo，可见 6 张表
```

失败会打印被什么拒绝，并以非零退出，所以可以放进流水线：
`dsh-db-mcp test demo && ...`。

## 权限

三道闸门，与面板上是同样三道：

- **全局开关**（`settings.json` 的 `allowWrite`，默认关），
- **单个数据源的锁**（`readOnly`，默认开），
- **表结构变更**（`allowDdl`，默认关）。

把其中任何一个**打开**——`allow-write on`、`read-only <id> off`、
`allow-ddl <id> on`——都需要交互终端，并手输确认词。这里故意没有 `--yes`：一个能
在无人值守时把开关翻开的参数，会让开关本身失去意义。非终端下命令直接拒绝、退出码
`2`、什么都不改；而安全方向（`allow-write off`、`read-only <id> on`、
`allow-ddl <id> off`）从不提问。

`dsh-db-mcp allow-write` 不带 on/off 只报状态，`read-only <id>` 和 `allow-ddl <id>`
也一样。

开关由即将执行语句的那个 Python 进程在**每次调用**时从 `settings.json` 重新读取，
所以关掉之后**下一次**调用就会被拒绝，包括很早就启动的客户端，不需要重启：

```sh
dsh-db-mcp allow-write off   # 这之后的 INSERT 会被拒绝
```

它保护什么、不保护什么，见
[safety.zh.md](safety.zh.md#哪些规则在-dsh-之外仍然生效)。一句话：手输确认词提高了
“手滑”的门槛，但它不是针对同一系统用户下其他程序的边界——那些程序可以自己改
`settings.json`。

切换开关会重写 `settings.json`，但只动它自己那一个字段：行数限制、文本策略、
追踪阈值、目录刷新那几个数字，以及任何本版本不认识的键，都原样留着。
`allow-write on` 不是一次恢复到默认值。

## 配置客户端

```sh
dsh-db-mcp client-config                  # 列出本平台有配置文件的客户端
dsh-db-mcp client-config cursor           # 写入
dsh-db-mcp client-config codex --print    # 只打印，不写
```

`--print` 是真正的预览：不写客户端文件、不写启动器、不生成密钥，连运行目录都不会创建。
它本来要写下去的内容全部打在标准输出上。

| 客户端 | 文件 |
| --- | --- |
| `vscode` | `%USERPROFILE%\.copilot\mcp-config.json`（或 `$COPILOT_HOME`） |
| `cursor` | `~/.cursor/mcp.json` |
| `jetbrains-air` | `~/.jetbrains/mcp/mcp.json` |
| `claude-code` | `~/.claude.json` |
| `claude-desktop` | `%APPDATA%\Claude\claude_desktop_config.json` |
| `codex` | `~/.codex/config.toml` |

写入用的是面板 **Connect** 页同一份逻辑，所以已有文件里其他条目、注释和排版都保留，
只替换 `dsh-db-mcp` 这一条。写两次也不会变成两条。独立页面也走这同一个调用，所以页面
上按一下和这里敲一行写出来的是同一条——包括下面那个 `install.json`，它先于需要它的
条目写下去。

`--http` 写的是共享端点（`http://127.0.0.1:8765/dsh-db-mcp`）而不是 stdio 条目。
那个端点只在 DSH 拉起它时存在，所以没装 DSH 的机器上 stdio 形式才是可用的那个。

### 写进去的条目启动的是什么

```json
{
  "command": "node",
  "args": ["<runtime>/dsh-db-mcp-launcher.mjs", "mcp"],
  "env": { "DB_MCP_RUNTIME": "<runtime>" }
}
```

不是 Python 路径，也不是某个带版本号的目录下的 `src/cli.js`：那两者都会被写它们的那
个版本冻住。启动器是运行目录里的一个小脚本，**每次启动时**重新解析已安装的包，然后
交给 `dsh-db-mcp mcp`。它需要客户端进程的 `PATH` 上有 `node`——就是跑
`npm install -g` 的那个 Node。（不带启动器的裸 stdio 条目仍然留给 DSH 面板用，它的
`command` 是一个字符串——探测出来的解释器路径——不会把探测结果那个对象写进去。）

### 启动器去哪里找包

怎么找取决于包是怎么装的，`install.json` 里记着是这三种里的哪一种：

| 记录的方式 | 含义 | 启动器怎么解析 |
| --- | --- | --- |
| `source` | 你自己在改的源码，或用 `file:` 装的 | 始终用记录下来的目录 |
| `project` | 某个项目 `node_modules` 里的依赖 | 始终用记录下来的目录 |
| `global` | `npm install -g` | 每次启动都用**当前这个 Node** 的全局目录 |

前两种是别的程序无从重新发现的目录，记录下来的路径就是答案，也就一直是答案。

全局安装不一样：它属于当时那个 Node，`nvm use` 一换就搬了家，而一个月前记下的路径，
指的是一个月前那个 Node。所以这种模式下记录的路径被丢掉，每次启动重新问：

1. 你设的 `DB_MCP_PACKAGE_DIR`——设错了是报错，不是回退；
2. 运行启动器的那个 Node 的 `npm root -g`，自定义 `npm_config_prefix` 也算数；
3. `node.exe` 所在目录下的 `node_modules`，给 PATH 上没有 `npm` 的机器兜底；
4. 还不行就停下。

它绝不会退回到属于另一个 Node 的副本。当前 Node 没有包，答案就是没有，消息会把话说清：
写出当前 Node 版本和它的可执行文件、列出找过哪些目录、给出能修好的两条命令：

```
dsh-db-mcp: cannot find dsh-db-mcp for node v24.12.0
(/usr/local/nvm/versions/node/v24.12.0/bin/node).
Looked in:
  /usr/local/nvm/versions/node/v24.12.0/lib/node_modules/dsh-db-mcp
a copy installed for another node version does not count. Install it for this one and
run client-config again:
  npm install -g dsh-db-mcp
  dsh-db-mcp client-config
```

这就是"解析"而不是"记录"的意义：`nvm use` 之后，要么那个 Node 有包并且真的跑它，
要么你被明确告知，而不是悄悄跑起磁盘上恰好还留着的旧副本。

`npm` 是通过 shell 问的。从 Node 的 CVE-2024-27980 缓解措施起，在 Windows 上直接
spawn `npm.cmd` 会抛 `EINVAL`，所以原来那条兜底在 Windows 上是死代码。

`setup` 和 `client-config` 会重写 `install.json`；`mcp` 从不写，因为客户端会反复启动
启动器，否则它们会在这个文件上互相打架。**npx 缓存路径是被有意拒绝的**：
`~/.npm/_npx/<hash>` 按哈希命名且会被回收，指向它的配置在升级或清理之后必然失效。
`client-config` 拒绝写这样的路径，启动器也拒绝用这样的路径。

这正是升级不需要重配的原因：`npm install -g dsh-db-mcp@latest` 原地替换，客户端下次
启动就解析到新副本，什么都不用改。卸载之后条目会指向空处，于是按上面的消息明确报错，
而不是悄悄跑一份旧副本；配置不会被自动改写，因为未经请求去改你的配置文件比报错更糟。

## 管理页

```sh
dsh-db-mcp ui
dsh-db-mcp ui --port 7788     # 用固定端口，而不是随机端口
```

`ui` 把 DSH 插件画的同一个面板从本包里起来，监听回环端口——正是这份文档要解决的情况：
机器上有 MCP 客户端，没有装 DSH。它首次运行不装任何东西；如果 Python 环境还不在，
**运行时诊断**页里有和插件同一个 `setup` 按钮。

它需要一个终端，在那里打印三行：

```
dsh-db-mcp ui: http://127.0.0.1:7788/#t=eyJ…
runtime: C:\Users\you\.dsh\db-mcp
```

打开那个链接。**它只能用于一次页面加载。** `#` 后面那段令牌从不经 URL 到达服务端
（fragment 不会被发送），所以页面把它换成会话令牌（`POST /ui/session`），从地址栏
抹掉，把会话令牌存在 `localStorage`，并在每个请求上带 `x-db-mcp-token` 头。同一个
标签页刷新还能用；拿这个链接再开一个标签页、或者明天再粘贴，都不能用了：重开
`ui`，用新打印的链接。

服务端返回的每一样东西都对着这个令牌校验，GET 也不例外；`Host` 头必须正好是
`127.0.0.1:<端口>`。会改动东西的请求还需要同源的 `Origin` 头——别的站点提交表单时
会带上它，所以这个检查是真的检查，不是走个形式。

### 页面在这里做不到什么

页面是插件的页面，但其中几个控件之所以存在，只是因为 DSH 里有智能体。没有 DSH 时，
它们既不在页面上，也被服务端拒绝，所以"藏起按钮"不是唯一一道门槛：

| 不可用 | 原因 |
| --- | --- |
| 工具开关（**工具**页） | 它只裁剪 DSH 智能体看到的工具，别的入口不读它。行数上限、长文本策略和成本额度保留 |
| 会话**访问范围**卡片 | 它按 DSH 会话 id 生效 |
| 启动共享 HTTP 端点 | 插件是为自己的智能体起它的；独立运行时没有常驻进程来托管 |
| 写入 **http** 客户端条目 | 同一个原因——只写走启动器的 stdio 条目 |
| 改 `disabledTools`、`httpEnabled`、`httpPort` | 这三个字段是 DSH 在读，而运行目录与它共用 |

直接请求这些会得到 `404`、`code: "dsh_only"`（写 http 客户端条目、以及上面那三个设置
字段是 `400`），也就是一个仍画着按钮的页面本会拿到的结果。设置项的拒绝发生在写入之前，
所以共用这个目录的 DSH 发现自己的文件一点没变。

### 测试连接

面板上的 **测试** 按钮意思是"现在就试"：同一个数据源刚刚超时过，它照样会再连一次，
而自动重试这时只会拿到冷却窗口的答复 ``… · N 秒后可重试``。这条规则和插件里的面板
一致——连接失败后的停顿是为了拦住不停重试的智能体，不是拦人——独立模式下也走同一条
路，靠的是宿主在调用上带的 `manual` 参数。

### 确认词

有五个动作会扩大服务端的权限，在这个页面里每一个都要先手输一个词：打开**全局写入**
（`allow-write`）、去掉某个数据源的**只读**（输入它的 id）、允许它做 **DDL**
（同样输入 id）、在新建/编辑表单里把这两项之一打开（同样输入 id）、以及列表里的
批量**可写**按钮——一次解除整个选择集的只读（输入 `writable`）。命令行
`allow-write on`、`read-only <id> off`、`allow-ddl <id> on` 问的是同样的词，
所以两个入口对"在确认什么"的理解一致。

这些入口在页面源码里写成了一张表（`POWER_DOORS`），不在表里的确认框根本不会出现，
所以新增一条放权的路径不可能漏登记——也不可能漏测试。收权的动作（恢复只读、关掉 DDL、
删除数据源）不问，因为安全方向不需要确认词。从 DBeaver 导入也不问：导入进来的数据源
一律是只读的。

这只是把误点的门槛抬高。它**不是**安全边界：页面和服务端是同一个系统用户，那个用户
能运行的程序就能发出同样的请求。它的意义在于——一次不留意的点击打不开一个库的写入。

### 退出

Ctrl+C、关掉窗口、30 分钟没有请求，三种都会结束页面。Python 子进程跟着走——返回前
进程已被停掉；就算 node 被 `SIGKILL`，也不会留下东西，因为服务端在 stdin 关闭时自己
退出。每个运行目录一条记录（`ui.json`）会拒绝第二个 `ui`；已死进程留下的记录不会挡住
下一次启动。

## 审计日志

每次 MCP 工具调用都会往 `$DSH_HOME/db-mcp/logs/audit.jsonl` 写一行，不管走哪种传输。
`dsh-db-mcp audit` 看尾部：

```
$ dsh-db-mcp audit --limit 5
file: C:\Users\you\.dsh\db-mcp\logs\audit.jsonl (128 total, showing 5)
2026-11-29T04:51:45.513Z  ok    list_datasources        -      cursor 1.2.0
2026-11-29T04:51:40.002Z  ok    execute_sql             demo   cursor 1.2.0
    select id, name from customers limit 5
```

语句里的字符串字面量被替换成 `?`，结果行和绑定值从不写入——这份文件回答的是谁跑了
什么，不是它返回了什么。

`mcp` 子命令自己在子进程里设置 `DB_MCP_AUDIT=1`，所以即使客户端配置由旧版本写出、
或是手写的，审计照样记。手写的 `python server/main.py` 条目没有这个变量，不会记录；
重跑一次 `client-config` 把它换掉即可。

## 直接运行服务

`dsh-db-mcp mcp` 就是客户端条目调用的东西，知道它做什么有用：它解析 venv，exec
`server/main.py --stdio`，stdout 原样交出，stderr 留给诊断。**stdout 上只有协议帧**
——没有 banner，没有版本行。venv 缺失时它在 stderr 上说清楚并非零退出，而不是吐出
任何会打断握手的内容。

你也可以自己跑 `python server/main.py`，它接受 `--stdio`（默认）、`--http`、`--sse`、
`--host`、`--port`、`--path`，见 [clients.zh.md](clients.zh.md)。

## Windows、macOS 和 Linux

安装方式和命令在三个平台上一样。不同的地方：

- venv 解释器在 Windows 是 `.venv/Scripts/python.exe`，其他平台是
  `.venv/bin/python`——`setup`、`test` 和 `mcp` 自己会判断；
- 客户端配置文件的路径见上表；
- Windows 上，启动客户端条目的进程其 `PATH` 里必须有 `node`，因为条目用 `node` 去跑
  启动器，而不是写死绝对路径。

## 命令行里刻意没有的东西

留给 `ui` 打开的面板：关系图和场景、trace 工具、会话级限制（它按 DSH 会话 id 生效，
在 DSH 之外没有意义）、工具开关（只影响 DSH 智能体看到的工具），以及 HTTP 端点——
命令行和独立页面都不开监听端口，唯一的例外是页面自己那个，而且只在回环地址上。
