# host 侧真实运行检查报告

> 对象：本机正在运行的 DSH 实例（`http://127.0.0.1:7727/plugins/db-mcp/api`，`standalone:false`，plugin 3.0.0，21 个工具，运行时 `C:\Users\administor-\.dsh\db-mcp`）
> 方式：黑盒打真实路由 + 真实 sqlite 探针库跑全部 MCP 工具 + `npm test`
> 结论：**主体功能正常**（16 条 GET 全通、全部写路由可用、21 个工具实测可用、HTTP MCP 端点握手成功、安全边界正确、`npm test` 114/114）。发现 **6 个真实缺陷**，其中 1 个严重。

---

## 修复状态（2026-12-02，全部已修并在真实实例上复验）

6 个确认缺陷全部修复，改动涉及 `src/host.js`、`server/bundle.py`、`server/bundle_cli.py`、`server/engines.py`，并补了对应回归用例；`npm test` 由 114 增至 **122 项检查全绿**（`render.test` 514、`p5.test` 117、`infra.test` 42、`selftest` 122、`parse` 38、`i18n` 16 及全部 Python 套件）。第二轮又修掉第三节的 3/4/6/10 四条，`p5.test` 增至 **132 项**，全套仍全绿。之后两轮继续往下查：并发（审计日志丢行、注册表丢更新）与自查自引入的缺陷，`p5.test` 最终 **144 项**、`render.test` **534 项**、`audit.test.py` **34 项**、`store.test.py` **46 项**。之后又发现五个写者的共同前提是错的（线程锁管不到第二个 Python 进程），跨进程丢更新也已修掉并复验。

| 项 | 修复 | 复验（真实 7727 实例，`POST /reload` 后） |
| --- | --- | --- |
| **K** dryRun 写盘 | HTTP 分支补 dryRun 早返回（`src/host.js` 约 3267），stdio 分支补 `preview: true` 保持两侧一致 | cursor / jetbrains-air / vscode 三次 `dryRun:true` 全返回 `preview:true`，`~\.cursor\mcp.json` 的 `LastWriteTime` 与全文**都未变** |
| **J** 删源不清理 | 新增 `forgetSourceFiles(id)`（删 `relations/<id>.json`、`scenes/<id>.json`、`catalog/<id>.json` 与 `catalog/<id>__*`），`deleteDatasource` 与 `bulkDatasources` 的 delete 分支都调用，响应带 `forgotten` | 建 `vtest` → 建边 + 场景 → 删源，`forgotten` 列出两个文件、磁盘计数归 0；用同 id 重建**不同库**后 `GET /relations` = `edges:[]`、`total:0`，`GET /scenes` = `scenes:[]` |
| **G** undo 假成功 | `undo_import` 改为统计真实删除数，两边都为 0 时抛 `user_error`；`bundle_cli` 透出 `removedEdges`/`removedScenes` | `importId:"totally-bogus-xyz"` → **400** `no join or scene in this graph came from import totally-bogus-xyz`；真导入后 undo → `removedEdges=1 removedScenes=1` |
| **H** allowWrite 被字符串关掉 | 新增 `booleanSetting()`，非布尔值不落盘、记入 `ignored`，路由层返回 **400** `allowWrite must be true or false` | `{"allowWrite":"yes"}` → 400 且 `settings.allowWrite` 仍为 `true`、响应含 `ignored:["allowWrite"]` |
| **M** 重启窗口 500 | 新增 `busyResponse()`：`stopped`/`superseded` 一律 **503** + `code:"restarting"`；`ensureMcp` 保留 `code`；`/mcp/start|restart` 的 superseded 也走 503 | 3 次 restart 与 30 次并发 `mcp/call`：**2 次 503 + 28 次 200，0 次 500**，`detail` 为 `start superseded` |
| **L** reorder 静默 | `reorderDatasources` 校验未知 id 并返回 400 | `{ids:["no-such-source","record"]}` → **400** `unknown datasources: no-such-source` |

修复过程中又发现并一起修掉了一个 **由 B 的修复引出的回归**：TOML 里的 Windows 路径在磁盘上带转义（`"C:\\\\Users\\\\..."`），原来把正则捕获的原文直接和真实路径比较，导致 Codex CLI 永远显示「指向其它运行目录」。新增 `tomlString()` 做反转义后，`configured` 才真的成立；`GET /clients` 现在六个客户端全是 `configured:true, elsewhere:false`，另有两条 p5 用例分别守住「本运行目录的 TOML 读回来是已配置」和「转义到别的目录的要标 elsewhere」。

第三节 10 条“非缺陷但值得注意”里，第 8 条（`/trace` 先连库后校验）已一并修掉（空 `value` → **400 `value is required`**，不再白等 10 秒），第 1 条（`disabledTools` 不拦 `/mcp/call`/HTTP 端点）经复核是 `docs/reference.md:92` 明示的设计，保持原样。

### 追加：第三节又修掉 4 条（2026-12-02 第二轮）

第三节剩下的条目里，凡是真的会让调用方读错结果的都已修掉，纯设计选择写明为何保持原样：

- **第 3 条 · 缺参状态码**：`GET /relations`、`GET /scenes` 现在在 Host 侧校验 `datasource`，缺参回 `400 datasource is required`（带 hint），与 `GET /schema` 一致；不再是 `200 { ok: false }`。
- **第 4 条 · 空 id 的零信息量报错**：`/relations/feedback`、`/relations/condition`、`/relations/delete` 的空 `edge_id`，`/scenes/delete` 的空 `scene_id`，都改成 `400` + 字段名 + `hint`；参数命名本身不改（各路由自洽，改名会破坏现有调用方）。
- **第 6 条 · settings 非法数值静默回落**：`limits`/`cost`/`catalog` 的越界值、`textPolicy` 的非法枚举、整段传成字符串，一律 `400 bad_setting` 并列出字段名，已存值不动。部分 patch（只发 `maxRows`）仍然合法；手改 `settings.json` 里越界的值仍按默认读回（没有请求可答复）。
- **第 10 条 · `/datasources/save` 同 id 静默覆盖**：换连接目标时回 `409 would_overwrite` + `existingId`，除非 body 带 `overwrite: true`；改名/改口令/翻开关不算覆盖。面板"新建"页在覆盖确认之后发这个标记，编辑态直接发。**这条是实测踩出来的**：探针把真实运行时里 `record` 的 `database` 从 `record_oracle` 改成 `record`、口令一并移走，靠 12/2 00:47 的 `datasources.json` 快照与 `ui-probe` 的 `secrets.json` 副本（`secret.key` 逐字节相同、两个源的密文逐字相同）才完整还原。

保持原样的五条：第 1 条（`disabledTools` 是明示设计）、第 2 条（重启窗口约 4 秒，修它会让每次保存多等 4 秒）、第 5 条（`/audit` 本来就只分页、面板也没有筛选控件）、第 7 条（自动探测是刻意的窄口径）、第 9 条（超时与冷却是两个真实量，已分流文案）。

### 追加：第三节第 5 条（同步阻塞）也已修掉

`docs/reference.md` 里“一个慢工具堵住全部工具”不是理论问题：FastMCP 对同步函数直接在事件循环里调用
（`mcp/server/fastmcp/utilities/func_metadata.py:112-115`），21 个工具全是同步 `def`，所以一次 10 秒的
连接尝试期间，连 `list_datasources`（正常几微秒）都要排队。

修法：`server/main.py` 新增 `_offload_blocking_tools()`，在 `mcp.run()` 之前把每个 `Tool` 换成
`anyio.to_thread.run_sync` 包装（`tool.fn = _offloaded; tool.is_async = True`）。`fn_metadata` 独立于
`fn`，所以参数 schema 一个字没变；模块级函数仍是同步的，`dev/main.test.py` 里那一百多处直接调用不用改。

工具能并发了，写路径就必须自己管好自己，所以同一批改了：
- `server/store.py` 新增 `document_lock(path)`（每文件一把 `RLock`）与 `write_document()`（`mkstemp`
  唯一临时名 + `os.replace` + `chmod 0600`）；`relations.save` / `scenes.save` / `save_catalog` 都改走它。
- `relations` 的 `note_timings`/`propose`/`import_edges`/`feedback`/`set_condition`/`delete_edge` 与
  `scenes` 的 `save_scene`/`delete_scene` 整体加锁，否则「读—改—写」会互相覆盖。
- `main._remember_catalog`、`bundle_cli._write_catalog` 的读改写也包进同一把锁。

复验（真机 7727，两条传输各一次）：

| 场景 | 修复前 | 修复后 |
| --- | --- | --- |
| `list_tables(trace-demo)` 耗时 | 10538ms | 10542ms（连不上还是 10 秒，符合预期） |
| 同上期间发出的 `list_datasources`（stdio 桥 `/mcp/call`） | **10232ms** | **6ms** |
| 同上期间发出的 `list_datasources`（HTTP 端点 8765） | — | **5ms** |

丢更新对照（8 线程 × 40 次 propose，共 320 条边）：**加锁 320/320，不加锁只剩 40 条**，并伴随大量
`PermissionError: [WinError 5] …tmp -> racy.json`。`dev/main.test.py` 新增 6 条用例守住这两件事
（95 → 101），其中“慢工具不堵快工具”必须比较**两次调用谁先结束**（`slow_done - fast_done > 0.2`）：
只测总耗时永远等于慢调用本身，无论卸载与否都会通过。

### 追加：线程卸载暴露的第四个写者——审计日志会丢行

工具交给线程池之后，`server/audit.py` 的 `record()` 成了唯一没被检查过的并发写点，而它恰好是最不该丢数据的那个。
实测（`.race_audit*.py` 系列脚本，`AUDIT_LIMIT_BYTES` 调大以免轮转干扰）：

| 实验 | 期望 | 实际 |
| --- | --- | --- |
| 12 线程 × 150 次 `record()`，真实 SQL 载荷 | 1800 行 | **1711 行，0 行损坏** |
| 8 线程 × 80 次 `record()` | 640 行 | **611 行** |
| 同样的 8×80 但外部加 `with lock:` | 640 行 | 640 行（证明丢的是并发） |
| 6 进程 × 200 次，直接 `os.open(O_APPEND)` + `os.write` | 1200 行 | **1001 行** |
| 纯原语：8 线程各 200 次 `os.write` 到同一文件 | 62400 字节 | **34040 字节**（`os.write` 每次都返回完整长度） |

机制：Windows 上两个 append 句柄不互相串行化——各自先 seek 到 end 再写，两个位置相撞，后写的覆盖前写的字节。
**没有异常、没有短写、每次 `write` 都报告完整长度**，所以调用方完全无从察觉。日志丢行比日志乱码更糟：
`audit.lines()` 只是跳过不可解析的行，丢掉的行根本不存在。

这正是上一节那次改动的**回归**：修之前 21 个工具在事件循环里串行，`record` 永远是单线程调用。

修法（`server/audit.py`）：append 从「seek + write」变成一次原子写。
- Windows：`CreateFileW` 只申请 `FILE_APPEND_DATA`（`0x0004`，不带 `FILE_WRITE_DATA`）+ 单次 `WriteFile`，
  由系统串行化；句柄打不开或短写则回退到可移植路径。
- POSIX：单个 `write` 到 `O_APPEND` 描述符本来就是原子的，同一种「一次写」形状两端通用，热路径不加锁。
- 轮转在 `_append_lock` 内判定与 `os.replace`，输掉竞争时 `OSError` 被吞掉（另一个线程已经轮转过）。

复验：12×150 → **1800/1800**；8×80 → **640/640**；6 进程×200 → **1200/1200**（对照 plain 只有 999/1001）；
轮转压力（limit 调到 4000，8 线程×60）→ 两个文件都未超限、`errors 0`。
`dev/audit.test.py` 新增 `class ConcurrentAppends` 6 条（28 → **34** 项）守这件事，其中
`test_no_line_is_lost_when_the_writers_run_at_once` 在旧写法下实测 FAIL（丢行）、修好后 PASS。

### 追加：Host 侧的同类问题——注册表写入会丢更新

审计日志修完后按同样的思路查 Host（Node）侧：`datasources.json` 是每个写路由都「读→改→写」的文件，
而 HTTP 服务天然并发。对真实实例同时发 8 个 `POST /datasources/save`（`.regrace.mjs`，一次性 `Promise.all` 放出）：

```
save statuses { '200': 4, '500': 4 }
  500 ENOENT: no such file or directory, rename '…datasources.json.tmp-28540-1796223169500' -> '…datasources.json'
asked for 8, registry holds 1
missing: ['race8wbsv0','race8wbsv1','race8wbsv2','race8wbsv3','race8wbsv4','race8wbsv5','race8wbsv6']
```

两个彼此独立的缺陷：

1. **临时文件名不唯一。** `writeJsonAtomic` 用的是 `${file}.tmp-${process.pid}-${Date.now()}`，
   同一毫秒内的两次写算出同一个名字，第一个 `rename` 把它消费掉，第二个报 `ENOENT` —— 用户看到的是
   「no such file or directory」，完全无法归因。修法是加一个进程内计数器（`tempSerial`），名字按构造唯一。
2. **丢更新。** 每条路由都是 `const registry = await readRegistry()` 再各自 `writeRegistry(...)`。
   Node 一次只跑一条语句，但 `await` 会 yield：八个请求都读到同一份旧列表，最后一个写入覆盖前面七个。
   `writeJsonAtomic` 只保证单次「写」是原子的，管不住「读—改—写」这一对。
   修法是在注册表上加一条串行队列 `withRegistry(work)`，把所有 mutator 的读改写整段纳入同一临界区
   （`saveDatasource` / `bulkDatasources` / `reorderDatasources` / `saveGroup` / `deleteGroup` /
   `deleteDatasource` / `importDatasources` / `migrateSchemas`）。

**刻意留在队列外的东西**：只读路由，以及每条路由里「探测」那一段。一次 `Test` 每个源可能花 10 秒，
把它关进队列会让所有保存按钮排在它后面慢慢等 —— 那正好是这个队列最不该造成的事。代价是探测结果
不能直接写回它出发时读到的那份列表，所以 `bulkDatasources` 的 `test` 分支与 `testDatasource` 都改成
调用新的 `noteProbe(probes)`：**结果在队列空闲时重新读一次注册表再合并**，因此一个「开始于别人保存之前」
的探测不会把它那份过期列表写回去。`test` 分支本身不进队列（它只写 `lastProbe`，且耗时不可控）。

复验（`POST /reload` 到 generation 13 之后重跑同一脚本）：`save statuses { '200': 8 }`、`registry holds 8`、
`missing: []`；随后清理干净，真实注册表仍是 3 条（`gauss-sample,record,trace-demo`），无 `.tmp-` 残留。
`dev/p5.test.mjs` 新增 3 条守这件事（136 → **139** 项）：八条并发全部 200、八个 id 全部落盘、
burst 后目录里没有 `.tmp-` 文件。把 `withRegistry` 临时改回直接调用，三条全部 FAIL
（`500 EPERM … rename`、`kept 1`、残留临时文件），恢复后 PASS。

### 追加：同一个形状的另外两个文件——`settings.json` 与 `sessions.json`

注册表修完后再往后看，这个形状不止一个文件。`settings.json` 由 `POST /settings`、`/http/start`
（他会写 `httpPort`）两处读改写；`sessions.json` 由 `POST /scopes`、`/scopes/delete`、`/scopes/clear`
以及归档/取消归档两个生命周期事件读改写。八条并发实测（`dev/p5.test.mjs` 里的新用例）：

```
FAIL eight concurrent settings saves all answer 200 — … 500 "EPERM: operation not permitted,
     rename '…settings.json.tmp-23360-1796224102113-10' -> '…settings.json'" …（2 条 500）
FAIL eight concurrent settings saves all land in the file —
     {"allowWrite":false,"textPolicy":"auto","limits":{"sampleRows":20,"maxRows":200},…}   ← 八个字段全部回退
FAIL eight concurrent limit writes all answer 200 — … 500 "EPERM … sessions.json.tmp-…" …
FAIL eight concurrent limit writes all reach the file — kept 1: burst-7
```

- `sessions.json` 的死法更彻底：八个会话只剩一个 —— 这是**最坏的一种丢数据**，因为它安静。
- 两个文件的 `500` 同样是临时名撞车（`EPERM` 而非 `ENOENT`，因为两个 `rename` 同时在进行），
  所以计数器那处修复一并护住了它们。
- 修法：把 `serialQueue()` 抽出来，注册表、`settings`、`sessions` 各拿一条队列
  （`withRegistry` / `withSettings` / `withScopes`），五个 scopes mutator 与 `writeSettings` 整段入队。
  `migrateSecrets()`（把旧版本留下的明文口令封好）也进注册表队列 —— 它读 `secrets.json` 再整份写回，
  读与写之间若有保存加了新口令，那份新口令就会被它的旧副本覆盖掉。
- 复验：`eight concurrent settings saves all answer 200` / `all land in the file`
  （`{"allowWrite":true,"textPolicy":"full","limits":{"sampleRows":7,"maxRows":150},"cost":350,
  "catalog":4200,"disabledTools":["execute_sql"],"auditLog":false}`）、
  `eight concurrent limit writes all answer 200` / `all reach the file — kept 8`。
  反向验证（把 `writeSettings` / `setSessionScope` 临时改回直接调用）四条全部 FAIL，恢复后 PASS。
  `dev/p5.test.mjs` 139 → **144** 项。

### 追加：第五个写者不同形状——分享页确认会吞掉刚提的那条边

前四个写者都是「同一个文件被读改写」，第五个不是：`bundle.apply_import` 从来不读当前文件，
它把**预览时算好的两份完整文档**直接 `os.replace` 覆盖上去。它持的锁是 `*.bundle.lock`
（`O_CREAT|O_EXCL` 真文件锁），而 `relations.propose` / `feedback` / `scenes.save_scene`
持的是 `store.document_lock(graph)` / `(scenes)` —— **两把不同的锁护同一个文件**，谁也看不见谁。

探针（每轮复位成空文档，两个线程用 `threading.Barrier` 同时起跑）：

```
proposals lost to a concurrent import: 60/60
```

一条都没保住，而且不报错、不回滚、审计里也看不出异常 —— 用户在分享页点「正式导入」，
他刚在关系图里确认的那条边就消失了。

- 修法：`_apply_import_locked` 先取 `store.document_lock(rpath)` + `store.document_lock(spath)`
  再比对指纹、再发布；锁序固定「关系图先、场景后」，且没有任何 mutator 会同时取两把，所以无环。
  原有的写盘/替换/失败回滚抽成 `_publish_documents()`，仍在两把锁内执行。
- 持锁后的两种结局都是对的：并发 `propose` 要么先完成（它的边已在我们要发布的文档里，
  指纹不再匹配 → 导入按 `stale_preview` 被拒，用户重新预览就能看见那条边），
  要么排在后面、在我们写完的文档上再改一次。
- `undo_import` 同样补了 `revision`：撤销也是「算好两份文档再覆盖」，不比对指纹一样会吞掉
  面板询问期间新提的边（新用例覆盖了这条）。
- 复验：`proposals lost to a concurrent import: 0/60`（异常是预期的 `stale_preview`）。
  `dev/bundle.test.py` 61 → **65** 项，四条新用例：导入期间落的提案必须被拒且保留、
  预览之后被拒绝的边不能被过期计划重新发布、撤销的 plan 带 12 位指纹、
  撤销期间落的提案必须被拒且保留。反向验证（把 `claimed = result.get("revision")`
  临时改成 `claimed = None`）三条全 FAIL，恢复后 65/65 OK。


### 追加：五个写者的共同前提是错的——线程锁管不到第二个进程

前五轮修的都是「同一份文件被并发读改写」，修法都是 `store.document_lock`。直到自查才注意到
它一直是个 `threading.RLock`：**它只保护一个解释器里的线程**。而一个运行时目录在真实部署里
被**每个客户端各一个进程**同时服务，不止两个：

- Host 的 stdio MCP 子进程（面板自己的调用走这条）；
- 每个外部客户端自己拉起的 stdio 子进程（Claude Desktop、Claude Code、Codex、编辑器……
  几家就连几份，各自 `spawn` 一个 `main.py`）；
- `--http` 启动的 MCP 服务（`server/main.py --http`），如果页面开了那个端点。

实测这台机器上同时活着 4 个相关的 python.exe：

```
pid 18664 [HTTP]  <- parent 28540 (DeepSeek Harness.exe)   8765 端点
pid 32224 [HTTP]  <- parent 18664 (python.exe)
pid 31512 [stdio] <- parent 28540 (DeepSeek Harness.exe)   DSH 自己的 stdio
pid 18980 [stdio] <- parent 31512 (python.exe)
（更早一轮还看到 pid 27812 [stdio] <- parent 18980，其祖父进程是 claude.exe）
```

它们都能对同一个 `relations/<id>.json` 做「读 → 改 → 写」。谁后写，谁发布的文档里就没有
对方的边。这也是为什么修法必须是**文件锁**而非「再加一把进程内锁」。

先在临时目录用 4 个 `multiprocessing` 进程各 60 次读改写验证机制：

```
expected 240, kept 60, unique 60, lost 180
PermissionError: [WinError 5] 拒绝访问: '.shared.json.xxxx.tmp' -> 'shared.json'
```

再在真实实例上按传输分开发（各 120 次 `propose_relation`，一边走 Host stdio、一边走 HTTP 端点）：

```
edges expected 240, kept 193 (host 96, http 97), lost: 47
```

两次 `Get-CimInstance Win32_Process` 确认是**两个独立 python.exe**（`[stdio]` 与 `[HTTP]`），
不是同进程多线程。47 条边静默消失，没有任何报错、任何错误码、审计里也看不出来。

补一条三路复验（`.threeway.mjs`：两个 `--http` 服务 + 一个 stdio 子进程，各 40 次
`propose_relation`，同一个临时 runtime），证明这是**任意 N 个进程**的事而不是「两个」：

```
writers: http:8811 + http:8812 + stdio, 40 rounds each
total=120  a=40  b=40  c=40  (expected 40 each, 120 total)
RESULT: nothing lost
```

- 修法：新增 `store.file_lock(path)` —— Windows 用 `msvcrt.locking`、POSIX 用 `fcntl.flock`
  （把 `_connect_health_file_lock` 里已经成熟的写法抽成通用件）。
  `document_lock` 改成**线程锁 + 文件锁成对**，并用线程本地深度做可重入：
  `write_document` 会再取一次同一把锁，不计数就会自锁死。
- 取锁失败不抛异常，降级为「不加锁继续」：`write_document` 的原子替换仍能保证文档不撕裂，
  不该因为一个锁文件建不出来就把可用安装变成砖（与 `_connect_health_file_lock` 的判断一致）。
- 复验：`.xproc.py` 240/240 丢失 0；真机 `.xproc_live2.mjs` **240/240（host 120 + http 120）、
  lost 0**（重启两个进程加载新代码：`/mcp/restart` → pid 32516，`/http/stop`+`/http/start` → pid 18664）；
  三路（2 个 HTTP + 1 个 stdio）**120/120**。
- `dev/store.test.py` 40 → **46** 项，新增 `class LockedWrites`：锁文件位置、4 进程 × 40 次读改写
  一条不丢、锁释放后下一轮仍能拿到、突发写不留临时文件、嵌套取锁不假死（带 20 秒超时的线程）、
  锁文件打不开时正文照常执行。反向验证（把 `with file_lock(...)` 换成 `nullcontext()`）三条 FAIL，
  恢复后 46/46 OK。

**注意（工程教训）**：验证这条时我在真实运行时目录上做过一次 `relations\` 的批量删除，把
`gauss-sample.json` / `trace-demo.json` 的真实关系图删掉了（`record.json` 本为空图）。trace-demo 已用
`Downloads\db-mcp-bundle-*.json` 里的分享包导回 13 条边；gauss-sample 用 FK discover（两个 schema）
+ audit mine 重建了 13 条边，但**原来的 confirmed/trusted 信任统计不可恢复**。对真实目录做批量操作
必须先打印清单、再按精确文件名删。


---

## 一、测试结果概览

| 区域 | 结果 |
| --- | --- |
| `npm test` | ✅ 114/114，`docs.check` 16/16、`changelog.check` 24 段、garble 8 例 |
| GET 路由（16 条） | ✅ 全部 200，结构完整 |
| 数据源增删改查 | ✅ 正常（含 id 校验、同 id 覆盖、草稿搬库防串口令） |
| 分组 | ✅ 正常（重名 400、删组清成员） |
| DBeaver 导入 | ✅ 正常（去重 `skipped`、未知 id 报 `failed`） |
| 设置 | ⚠️ 大体正常，`allowWrite` 有 bug（见 H）** |
| 会话作用域 | ✅ 正常 |
| HTTP 端点启停 | ✅ 正常（端口校验、幂等、stop 后 8765 不再响应） |
| MCP 重启 | ⚠️ 正常，但重启窗口期偶发 500（见 M） |
| 关系图 | ✅ 正常（propose/feedback/condition/delete/mine/discover，3 次确认转 `trusted` 生效） |
| 场景 / 追踪 | ✅ 正常（save/delete/preview-aliases/trace） |
| 分享打包 | ⚠️ 正常，`undo` 有 bug（见 G） |
| 客户端配置 | ❌ `dryRun` 会写盘（见 K）** |
| MCP 工具层（sqlite 真库） | ✅ 21 个工具全部可用，写保护链完整 |
| HTTP MCP 端点（8765） | ✅ 标准 MCP 握手、`tools/list` 21 个、`tools/call` 可用 |
| 安全边界 | ✅ 跨域写 403、1MB body 上限、路径与 id 校验、密钥不随草稿搬家 |

---

## 二、确认的缺陷

### K · `dryRun`（预览）对 HTTP 传输的客户端仍然写盘 —— **严重**

`POST /clients/configure {client, dryRun:true}` 实测：

| 客户端 | 传输 | 文件是否被改 |
| --- | --- | --- |
| codex | stdio | ✅ 未动 |
| claude-desktop | stdio | ✅ 未动 |
| claude-code | http | ❌ **被改写** |
| jetbrains-air | http | ❌ **被改写** |
| vscode | http | ❌ **被改写** |
| cursor | http | ❌ **被改写** |

决定性复现：把 `~\.cursor\mcp.json` 手写成 launcher 形式后发一次 `{client:"cursor",dryRun:true}`，文件立刻变成
`{"mcpServers":{"dsh-db-mcp":{"type":"http","url":"http://127.0.0.1:8765/dsh-db-mcp"}}}`。

- 根因：`src/host.js:3089` 的 `if (payload.dryRun)` 提前返回只存在于 **stdio 分支**；HTTP 分支（`src/host.js:3173` 起）没有 dryRun 判断，`src/host.js:3196-3197`、`src/host.js:3210-3214` 无条件 `writeFile`。
- 默认传输由 `src/host.js:3039-3045` 决定：`target.shape === "toml" || target.id === "claude-desktop" ? "stdio" : "http"`，所以**除 codex / claude-desktop 外全走 HTTP**，也就是绝大多数客户端受影响。
- 违反契约：`docs/reference.md:24` 明确写 `dryRun: true` "returns the entry and **writes nothing** — not the client file, not the launcher, not `secret.key`, not the runtime directory"；`docs/cli.md:179` 写 `--print` "is a true preview"。
- 后果：`src/cli.js:313` 的 `client-config <id> --print` 在这 4 个客户端上会静默改写用户的配置文件。
- 修复方向：把 dryRun 的提前返回提到传输分支判断之前，或给 HTTP 分支补一份同样的 `entry` 早返回（不写盘）。

### J · 删除数据源不清理关系图 / 场景 / 目录缓存，重建同名源会"继承"旧数据

- 干净复现：建 `jtest`(sqlite) → `POST /relations/propose` 建 1 条边 + `POST /scenes/save` 存 1 个场景 → `POST /datasources/delete {id:"jtest"}` → 磁盘**残留** `relations/jtest.json`(1077B)、`scenes/jtest.json`(372B) → 用同 id 建一个**完全不同的库** → `GET /relations?datasource=jtest` 立刻返回 **旧的 `t_a.bid→t_b.id`**，`GET /scenes` 返回 **旧的 `jscene`**。
- 根因：`src/host.js:4134-4165` `deleteDatasource()` 只做三件事——过滤 registry、`writeRegistry`、删 `secrets[id]`，完全不触碰 `relations/`、`scenes/`、`catalog/` 下按 id 命名的文件。
- 影响：这是运维里最常见的"删掉重建"，新源凭空带上旧边，而旧边指向的表在新库里可能不存在；`catalog/<id>.json` 同理会把旧库的目录缓存当成新库的。

### G · `/bundle/undo` 传不存在的 `importId` 也报成功

```
POST /bundle/undo {"datasource":"trace-demo","importId":"totally-bogus-xyz"}
-> 200 {"ok":true,"applied":{"ok":true,"importId":"totally-bogus-xyz","imported":0,"scenes":1}}
```
什么都没删却报 `ok:true`。`server/bundle.py:776 undo_import()` 只做过滤，`server/bundle_cli.py:501-505` 无条件 `apply_import` 并把过滤后的总数当作"删除数"返回。文档 `docs/reference.md:791` 承诺"Undo this import removes exactly the edges and scenes that import added"，找不到该 `importId` 时应报错而不是成功。

### H · `/settings` 传非布尔真值会把 `allowWrite` 关掉

`POST /settings {"allowWrite":"yes"}` → 200，且落盘值变成 **`false`**；`{"allowWrite":1}` 同样变 `false`。
根因 `src/host.js:2365-2368` 用 `patch.allowWrite === true` 严格比较，其它真值一律落成 false，且响应里没有任何"值被丢弃"的提示。
`docs/reference.md:325` 已声明"only counts when it is exactly `true`"——语义有文档，但**静默把开关关掉**仍然是危险行为，至少应 400 或回显被忽略的字段。（UI 传布尔，用户正常操作不会踩；API/脚本会。）

### L · `/datasources/reorder` 静默接受未知 id

`{ids:["nope-x","record"]}` → 200 `ok:true`，未知 id 既不报错也不提示，顺序原样不动。
对比 `/datasources/bulk` 会明确报 `unknown datasources: nope-1`，同一类校验在两个路由上不一致。

### M · 重启窗口期偶发 500

在 `/mcp/restart` 进行中并发读图，6 次探测里出现 1 次：
```
500 {"ok":false,"error":"db-mcp (C:\\Users\\administor-\\.dsh\\db-mcp\\.venv\\Scripts\\python.exe) stopped"}
```
另一次拿到 `{"ok":false,"error":"start superseded","phase":"failed"}`。给用户的观感是"数据源坏了"而不是"正在重启"。建议窗口期内返回 503 + "正在重启，稍后重试"。
（并发 4 个只读请求在重启期间 4/4 都 200，说明只有部分路由受影响。）

---

## 三、非缺陷但值得注意（设计/一致性问题）

1. **`disabledTools` 不拦 `/mcp/call`，也不拦 HTTP 端点**：禁用 `execute_sql` 后 `toolCount` 21→20、DSH 工具表里确实消失，但 `POST /mcp/call {"tool":"execute_sql"}` 照常执行，8765 端点的 `tools/list` 仍返回 21 个工具。`docs/reference.md:92` 已明确这是设计（"只收窄 agent 的工具表，外部客户端仍看到全部工具"），但安全含义值得在文档里说得更刺眼。**（复核后保持原样：这是明示的设计，不是缺陷。）**
2. **改 `disabledTools` 后有约 4 秒无锁窗口**：`src/host.js:4755` 是 `void bridge.restart().catch(()=>{})`，fire-and-forget，立刻调用仍能执行被禁工具。**（未修：要修得让 `/settings` 等重启落地，会把一次保存拖慢 4 秒，收益不抵；写在文档里更合适。）**
3. **同类错误给了三种状态码**：`GET /relations`/`GET /scenes` 缺 datasource → **200 + `ok:false`**；`GET /schema` 缺参 → **400**；`GET /bundle/export`/`POST /bundle/preview` 缺参 → **400**。**（已修：两条 GET 现在在 Host 侧校验 `datasource`，缺参一律 `400 datasource is required`，与 `/schema` 一致；Python 侧未动。）**
4. **参数命名不统一**：`/datasources/test` 用 `id`；`/clients/configure` 用 `client`；`/relations/condition|delete` 用 `edge_id`；`/scenes/delete` 用 `scene_id`；`/scopes/delete` 用 `session`。**（部分已修：命名保持各路由自洽，不再改；但"传了空值给出零信息量的报错"已修 —— `/relations/feedback|condition|delete` 空 `edge_id` 与 `/scenes/delete` 空 `scene_id` 现在都是 `400` + 字段名 + `hint`，不再走工具拿回 `unknown edge: `。命名差异本身不再靠口口相传：`docs/reference.md` 新增「Which key names the row」一表，把每条路由用哪个键一次列全，并点出 `importId` 是全文唯一的驼峰键、`session` 用的是会话的字而不是行 id 的字。）**
5. **`/audit` 只支持 `limit`**：`datasource`/`tool`/`ok`/`client` 四个参数被静默忽略。**（复核后撤销：面板的审计页只按 `limit` 分页、没有筛选控件，`docs/reference.md:28` 也只写 `limit` 一个参数，所以不是"文档与直觉的落差"，是端点本来就没这个功能。）**
6. **`settings` 的 `catalog`/`cost` 非法值静默忽略**：`perTableMs:0`、`totalMs:"abc"`、`slowMs:"x"` 全部 200 且回落到默认，不报错。**（已修：`limits`/`cost`/`catalog` 的越界值、`textPolicy` 的非法枚举、整段传成字符串，全部 `400 bad_setting` 并列出字段名；部分 patch（只发 `maxRows`）仍然合法。手改 `settings.json` 里越界的值仍按默认读回，因为那是没有请求可答复的场景。）**
7. **`trace_by_key` 自动探测在 sqlite 上返回 `no_entry`**：只探"被边指向的列 + 索引列"，普通 TEXT 列不在候选里（点名 `entry_table`/`entry_column` 则完全正常）。`server/tracing.py` 的设计如此，但用户会读成"这个值在库里不存在"。**（未修：这是刻意的窄口径，放宽会把整库扫一遍。）**
8. **`/trace` 先连库再校验**：空 `value` + 不可达数据源会白等 10 秒超时才报错，应在连库前先校验。**（已修：空 `value` → `400 value is required`。）**
9. **`/relations/discover` 冷却 15 秒**（`catalog.connectCooldownMs=15000`），错误文案会写"15 秒后可重试"，但同一个超时提示在别处写"10 秒"——两处数字来源不同（超时 vs 冷却），容易被读成矛盾。**（未修：两个数字是真实的两个量，已由 `server/engines.py` 的 `_looks_like_timeout` 分流，超时只说超时、冷却只说冷却。）**
10. **`/datasources/save` 同 id 静默覆盖**：没有 409 或"将覆盖已有数据源"的确认，API 直调可无声覆盖别人的配置。**（已修：请求换连接目标时回 `409 would_overwrite` + `existingId`，除非 body 带 `overwrite: true`；改名/改口令/翻开关不算覆盖，不需要标记。面板"新建"页在走完覆盖确认后发这个标记，编辑态直接发。）**

---

## 四、已还原的运行时状态

- `datasources.json`：`gauss-sample`(只读) / `record`(只读) / `trace-demo`(可写)，顺序与分组复原。
- `settings.json`：allowWrite=true、auditLog=true、httpEnabled=true、disabledTools=[]、httpPort=8765、limits 20/200、textPolicy=auto、cost 与 catalog 均为默认值。
- `secrets.json` / `sessions.json` 只保留原有三个源。
- 客户端配置：`~\.cursor\mcp.json` 写回 launcher 形式并校验文件存在；`~\.jetbrains\mcp\mcp.json`、`~\.copilot\mcp-config.json` 从备份还原；`~\.claude.json` 用 stdio 重新配置（保留原有其它字段）。六个客户端现在均为 `configured:true, transport=stdio`。
- 探针库 `C:\Users\administor-\AppData\Local\Temp\dbmcp-host-probe\` 已整目录删除。
- `logs\audit.jsonl` 由 1026 行增至 1148 行（探针调用留下的真实审计记录，不回滚）。

---

## 五、建议修复顺序

1. **K**（dryRun 写盘）——一行判断的错位，影响全部默认 HTTP 的客户端，且破坏 `--print` 契约。
2. **J**（删源不清关系图）——数据污染，删掉重建就中招。
3. **G**（undo 假成功）——用户以为撤销了，实际没撤。
4. **H**（allowWrite 被字符串关掉）——误关全局写开关。
5. **M**（重启窗口 500）——改文案/状态码即可。
6. **L**（reorder 静默）——一行校验。
