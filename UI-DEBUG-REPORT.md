# dsh-db-mcp 浏览器 UI 真实调试报告

- 调试对象：dsh-db-mcp 3.0.0（phase P7）面板 UI，11 个 tab 全量点测
- 调试方式：独立沙盒实例（`ui/server.mjs`，端口 7263）+ 真实 sqlite 数据（9 张表）+ Playwright 真实点击
- 真实运行时 `C:\Users\administor-\.dsh\db-mcp` 全程未被触碰
- `npm test` 全量：退出码 0（`ui-server 114/114 checks passed`，`render`/`i18n`/`docs`/`changelog` 全绿）

**结论：UI 主体功能扎实，11 个 tab 全部可用；发现 6 个真 bug（2 个会让用户拿到错误结论，1 个功能直接不可用），全部落在测试盲区。**

---

## 修复状态（2026-12-02，6 个 bug 全部已修）

改动落在 `client.parts/app.js`、`client.parts/dict.js`、`src/host.js`、`server/bundle.py`、`server/bundle_cli.py`、`server/engines.py`、`server/tracing.py`，`client.js` 已重新构建（610734 字节），并补了 8 条回归用例（正是第六节列的四个盲区）。

| Bug | 修复 | 回归守护 |
| --- | --- | --- |
| **A** 分享页数字恒 0 | 新增 `sharePlan(data)` 把 `plan`/`applied` 信封展开，`previewBundle`/`importBundleForReal`/`renderShare` 全部改读 `plan.*`；后端 `import_bundle` 的 plan 补上 `scenes` 计数（前端读的顶层 `scenes` 数组从不存在） | `render.test` 新增「the plan is unwrapped from the envelope」并禁止回读 `sharePreview.<字段>` |
| **D** 搜索框崩 | `onChange: remember('graphQuery', setGraphQuery)`（原多包一层，setter 收到 event 后抛错） | `render.test` 新增：用柯里化 setter 直接调 `TextInput.props.onChange({target:{value}})`，断言收到的是文本 |
| **C** `[object Object]` | 未跟随的边改为读 `{table, column}` 并渲染 `` `${table}.${column}` `` | `render.test` 的 fixture 由字符串 `'t_trans'` 换成对象，断言源码含 `reach.table` / `reach.column` 且不再出现 `${item.wouldReach}` |
| **E** 弱关联无 stages 编辑器 | 新增完整阶段编辑器（名称/表/locate 三选/显示列/删除/添加），并联动清理引用该阶段的弱关联；`scene.stage*` 12 个中英文键已加 | `i18n.test` 16/16（键数与 en/zh 对齐） |
| **B** 已配置误报 | `inspectClients()` 改为比对条目是否真指向本 runtime（`env.DB_MCP_RUNTIME`、launcher 所在目录、`server/main.py` 路径），新增 `elsewhere` 字段，UI 显示「指向其它运行目录」 | `p5.test` 新增：写一条指向已删除目录的条目 → `configured:false, elsewhere:true`；重写后 → `configured:true, elsewhere:false` |
| **F** 新建页静默覆盖 | 复用已存在的 id 时先走危险确认（`POWER_DOORS` 新增 `form-overwrite` 门），确认后才真正覆盖 | `render.test` 的门数量断言随之更新为 7 |

另：第三节的文案/口径问题本轮一并处理了第 1、2、6、7、8、9、10、11、12 条——

- **#1 超时 hint**：`server/engines.py` 新增 `_connect_failure_hint()`，只有 `_looks_like_timeout()` 判定为真超时时才给 `catalog.connectTimeoutMs` 提示，其余给「服务器拒绝连接或握手失败，请检查主机、端口、库名与凭据」。实测：MySQL 被拒、PostgreSQL 被 RST 都不再说“超时”，真超时（gauss 15432）仍正确提示。
- **#2 未知 vs 没有**：`client.parts/app.js` 的成员表区改为 `catalogue.length === 0 && !sceneCatalogError`，有错误时只显示错误行。
- **#6 重复添加边**：`proposeEdge` 读 `payload.created === false || payload.reopened === true`，改提示 `notice.edgeExisted`（这条连接本来就在关系图里——没有新增）。
- **#7 挖掘无新增**：`mineEdges` 读 `payload.imported`，0 条时提示 `notice.minedNone`。
- **#8 扫描按钮无提示**：空路径时按钮保持 disabled，但下面多一行 `graph.scanNeedRoot`（先选一个项目目录——扫描只读这个项目里的 SQL）。
- **#9 批量口径**：全选标签改成「勾选这 N 个」（只数当前过滤结果），并在选中数与可见数不一致时提示「共勾选 X 个，其中 Y 个在当前筛选结果里」。
- **#10 sqlite 空表单**：`submit()` 按 `needsCredentials` 分流，sqlite 提示「数据库文件路径是必填项」而不是「连接串、用户与口令都是必填项」。
- **#11 reorder 静默**：后端改为 400 + `unknown datasources: <ids>`（详见 HOST-CHECK-REPORT）。
- **#12 不支持的连接串**：解析徽章按 `parsed.code` 分三类，分别说「不支持这类数据库 / 不支持这个 JDBC 驱动 / 无法识别」。

第 3、4、5 条（错误本地化不统一、点名后 still 不展示 `entry.candidates` 的原因、`too_many` 与「连错列」措辞）属本地化与措辞打磨，留待 i18n 专项。

### 第三轮：自查上一轮改动，发现两个由修复引入的缺陷（2026-12-02 晚）

前两轮改了很多面板代码，所以这一轮回头审自己的改动，真机复现出两条：

| 缺陷 | 现象 | 根因 | 修法与守护 |
| --- | --- | --- | --- |
| **覆盖门点了确认仍然失败** | 新建页复用已存在 id → 危险确认 → 点「确认」→ 服务端回 `409`，提示「已经存在，而且指向另一个连接」——先让用户批准替换，再拒绝替换 | 门的 `run` 里 `setOverwriteFor(typedId)` 是异步 state，同一 tick 调用的 `submit(true)` 一路走到 `doSubmit` 读到的仍是旧值 `''`，body 里 `overwrite` 发的是 `false` | 批准改为**参数**传递：`submit(true)` → `askDdlIfWidening(overwriteOk)` → `doSubmit(overwriteOk)`，body 用 `Boolean(editing) \|\| overwriteOk === true \|\| overwriteFor === draft.id.trim()`。`render.test` 三条断言钉住（确认按钮重新提交、批准穿过两道权限门、body 真的带上） |
| **手工填的表单存不进去** | 只填「更多设置」（类型/文件名/标识符）→「测试」能跑通 →「保存」被拦，还提示「数据库文件路径是必填项」（该字段明明已填） | `submit()` 的 `gaps.url = !raw.trim()` 无条件要求「连接串」文本框，而 `testDraft()` 只按结构化字段判断完整性——两条路径标准不一致 | `gaps.url = !raw.trim() && incomplete`：连接串只在它是否是唯一可能提供地址的东西时才必填（与测试按钮同一套规则）；提示语也回到 `form.invalid`。`render.test` 两条断言钉住 |

同轮还修掉一处文案反义：两条 `409` 共用 `existingId`，撞 id 覆盖的那条复用了 `form.duplicate` 的「同一个地址和用户已经存在，直接用那一条即可」——意思正好说反。现在按 `code` 分流，`would_overwrite` 有独立文案（`form.overwriteRefused`）与独立错误码翻译（`code.wouldOverwrite`）。

---

## 一、必须修（用户会拿到错误结论 / 功能不可用）

### BUG A：分享页预览与导入的数字恒为 0，但数据**真的被写进去了**

后端把结果包在信封里，前端按顶层字段读。

| 位置 | 代码 |
| --- | --- |
| `server/bundle_cli.py:477` | `return {"ok": True, "plan": plan}` |
| `server/bundle_cli.py:499` | `return {"ok": True, "applied": applied, "importId": result.get("importId")}` |
| `client.parts/app.js:5252-5255` | `sharePreview.conflicts` / `.stale` / `.scenes` / `.downgraded` |
| `client.parts/app.js:5540` | `sharePreview.fingerprintMatches` |
| `client.parts/app.js:3672` | `data.imported`、`(data.scenes \|\| []).length` |
| `client.parts/app.js:5602` | `sharePreview.imported`、`scenes.length` |

实测（`uitest`，包内含 1 条边 + 1 个场景）：

```
POST /plugins/db-mcp/api/bundle/preview
→ {"ok":true,"plan":{"imported":1,"updated":0,"skipped":0,
     "downgraded":[{"edge":"e_c74caa",...,"reason":"missing_table"}],
     "revision":"5ef5fbd259bd","fingerprint":"c74caa82a1fd",
     "fingerprintMatches":false,"importId":"i_abbe25f230"}}
```

页面显示：

```
将新增 0 条连接、0 个场景。
包指纹: — — 端点集合不同
```

点「正式导入」后页面显示 `已导入——0 条连接、0 个场景。`，而 `GET /relations?datasource=uitest` 确实新增了 `e_2fbb57`（`t_order.customer_id → t_customer.id`，`source: imported`），`GET /scenes` 也确实新增了 `s_8623b853ff「示例场景」`。

额外丢失的信息还包括：`downgraded` 明细（哪条边为什么被降级，比如 `missing_table`）、`conflicts`、`catalogStale`。

唯一侥幸正常的是「撤销本次导入」——因为 import 响应顶层确实有 `importId`。

**修法（二选一，需同步 cli 测试）**：前端改读 `data.plan.*` / `data.applied.*`；或后端把 `plan`/`applied` 展开到顶层。

---

### BUG D：关系图的搜索框一输入就崩，**完全不能用**

```
TypeError: Cannot read properties of undefined (reading 'value')
    at Object.onChange (client.js:11148:91)
    at onChange (client.js:5210:36)
```

`TextInput` 的契约是「回调收到字符串」（`client.parts/app.js:553`）：

```js
onChange: (event) => props.onChange(event.target.value)
```

但关系图搜索框按「回调收到事件」写（`client.parts/app.js:6488`，构建产物 `client.js:11148`）：

```js
onChange: (event) => remember('graphQuery', setGraphQuery)(event.target.value),
```

回调里的 `event` 实际是字符串，`.target` 为 `undefined` → 抛错。实测输入 `refund` 后 `value` 仍是空串、边数仍是 7 条。

对比：追踪页 `client.parts/app.js:8284` 用的是原生 `h('input')`，传的是真 event，所以正常。全仓挂在 `h(TextInput, ...)` 上的 12 处里只有这一处写错。

**修法**：`onChange: remember('graphQuery', setGraphQuery)`。

---

### BUG C：追踪页「未跟随的边」渲染成 `[object Object]`

后端返回对象（`server/tracing.py:1481` / `:1489`）：

```python
"wouldReach": {"table": to.get("table"), "column": to.get("column")},
```

前端直接插值（`client.parts/app.js:8578`，构建产物 `client.js:13238`）：

```js
item.wouldReach ? ` → ${item.wouldReach}` : '',
```

页面实际显示：

```
customer.region_code → region.code → [object Object]
payment.order_no → sales_order.order_no → [object Object]
```

**修法**：`` `${item.wouldReach.table}.${item.wouldReach.column}` ``，或后端直接给字符串。

---

### BUG E：弱关联表单永远填不全 ——**UI 没有 stages 编辑器，功能不可用**

- 后端完全支持 stages：直接 POST `/scenes/save` 带 `stages:[{name:'head',table:'customer'}]` + `weak_match:[{fromStage:'head',fromColumn:'code',toColumn:'sales_order.customer_code',op:'eq'}]` → **200 ok**，回读 `stages: ['head']`、`weakMatch: [{fromStage:'head',...}]`。
- 前端**没有任何 stages 编辑入口**：`client.parts/app.js` 里 `scene.stage` 只出现 1 次（`:8219` 只读的 `canReadByStage`）；`client.parts/dict.js` 里没有 `scene.stage*` 系列 key；草稿 `stages: []` 恒为空（`:4093` 初始化、`:4131` 提交透传）。
- 于是弱关联表单的「来自阶段」下拉（`client.parts/app.js:7075`）**只有 1 个占位选项**，用户永远选不出合法值，保存时一律被后端拒绝：

```
a weak match needs fromStage, fromColumn and toColumn
— name the stage whose row supplies the value, and the column to compare
```

- 更糟：失败提示与成功提示**同时留在屏幕上** —— 红字报错旁边是绿色的 `已保存场景「customer」。`（`client.parts/app.js:4142` 的 `setNotice` 与 `:4138` 的 `setSceneError` 互不清除）。

**修法**：补 stages 编辑器（stage 名 + 所属表 + 定位方式），或在没有 stages 时禁用/隐藏弱关联区并说明原因；同时修成功/失败提示并存。

---

## 二、应该修（提示不可信）

### BUG B：「已配置」只看 key 在不在，不看它能不能用

`src/host.js:2982` `configured = Boolean(entry)`；TOML 分支（`src/host.js:2963-2965`）只做 `text.includes("[mcp_servers.dsh-db-mcp]")`。

实测三处误报：

1. `C:\Users\administor-\.claude.json` 里 `command` 的值是**一个对象**而不是字符串：
   ```json
   "command": {"ok":true,"command":"python","version":"3.13.7",
                "attempts":[{"ok":true,"command":"python","version":"3.13.7"}]}
   ```
   `args` 还指向已不存在的 `...\.agents\worktrees\dsh-050a512f-4d84\server\main.py`（`Test-Path` = False）。这样的条目 Claude Code 根本起不来，UI 照样打勾「已配置·stdio」。
2. Cursor 配置指向已删除的 `...\Temp\dbmcp-cli-test-66DIOD\dsh-db-mcp-launcher.mjs`，UI 仍打勾。
3. `transport` 判定 `entry.command || entry.type === "local"`（`src/host.js:2987`）—— `command` 是对象也算 truthy。

注：写入侧的同类 bug **已修**（提交 `2c76408 fix(config): 裸 stdio 条目的 command 是字符串，不是探测结果对象`，`src/host.js:2898-2904` 现在是 `((await detectPython(...)) || {}).command || null`），上面第 1 条是旧版本写下的历史残留。所以这是**判定侧的独立问题**。

**修法**：`configured` 时再比对 command/args/env.DB_MCP_RUNTIME 是否等于当前 runtime；不一致就显示「指向其它运行目录」。

---

### BUG F：新建页复用已存在的标识符会**静默覆盖**已有数据源（含类型）

实测：新建页填 `jdbc:postgresql://u:p@h:5432/db?ssl=true`，把标识符改成已存在的 `uitest`，点保存 →

```
已保存 db。连接目标变了，写权限和 DDL 已收回——确认新目标后可按需重新开启。
```

`uitest` 被原地改写为 `kind:"postgres", target:"h:5432/db"`，原 sqlite 配置被覆盖（`createdAt` 保持不变）。UI 没有「已存在，是否覆盖」的二次确认。

成因不是服务端去重失效，而是前端在「新建」态也把标识符当 `id` 提交（`client.parts/app.js:1156-1170`），服务端据此判定为更新（`src/host.js:3747` 的 `if (!existing)` 分支被跳过）。

**修法**：前端在新建态提交前比对本地 `sources`；或服务端在 `existing` 非空但没带编辑标记时要求显式确认。

---

## 三、文案 / 一致性（影响信任，不阻断）

| # | 问题 | 位置 |
| --- | --- | --- |
| 1 | **任何连接失败都被拼上「连接超时（10 秒）」**。实测 `198.18.0.91:5433` 是 3 秒内被 RST（`server closed the connection unexpectedly`），仍提示「连接超时（10 秒），可在设置里调整 `/ connection timed out after 10s; raise catalog.connectTimeoutMs`」。跟着 hint 改配置永远修不好。真正超时路径在 `server/engines.py:775`，另三处（`:1082` postgres、`:1337` mysql、`:1379` oracle）是「任何失败都说超时」。文案函数 `server/engines.py:526 _connect_timeout_hint(seconds)`。 |
| 2 | **「未知」被说成「没有」**：场景页成员表区同时渲染红色 `the connection did not answer within 10s` 和中性 `这个数据源没有列出任何表。` |
| 3 | **错误本地化不一致**：追踪页有中文（`连接超时（10 秒）…`），关系图/场景/DBeaver 页是纯英文原文。 |
| 4 | **入口点错也不说清**：`entry_table`/`entry_column` 点名后仍未命中时，warn 依然是 `no column held 'X' in any table worth probing — name the entry table and column if you know where it lives`，与用户「已经点名」的动作矛盾。真正信息在 `entry.candidates[].reason/matches` 里但 UI 不展示（`server/tracing.py:1058-1067`）。 |
| 5 | **拒绝理由与提示错配**：点「连错列」后 toast 说 `已标记：命中过多`、行内说 `匹配到过多行（连错列）` —— 这其实是设计（三个理由都归 `too_many` verdict，见 `client.parts/app.js:6175`），但措辞读起来像 bug，建议改成 `已标记：连错列（命中过多）`。 |
| 6 | **重复添加已存在的边仍报成功**：`连接已记录，起始状态为待确认。`，实际是静默 upsert 到已有边，用户看不到「已存在」。 |
| 7 | **「从日志挖掘」无新增也说成功**：`已从审计日志挖掘表间连接——它们以「待确认」状态进入关系图。`，边数不变。 |
| 8 | **扫描项目目录为空时按钮 disabled 但无提示**，视觉上像可点。 |
| 9 | **批量条数字口径不一**：`全选 2 个` 与 `已配置 7 个` 并列（后者不随过滤变化）。 |
| 10 | 空表单提示 `连接串、用户与口令都是必填项`，但 sqlite 类型只需文件路径（实测不填 user 也能保存）。 |
| 11 | `/datasources/reorder` 传不存在的 id 返回 200 并静默忽略，与其它端点的严格校验不一致。 |
| 12 | 连接串不支持 SQL Server 时只提示「无法识别」，没列支持的类型。 |

## 四、安全记录（不算漏洞，但值得知道）

- ~~页面内 `fetch(..., {headers:{'x-db-mcp-token':'bogus'}})` → 200 且返回完整数据源列表。~~ **已复核为误判。** 复核时用真机 HTTP 逐条打：无 token、`x-db-mcp-token: bogus`、`x-db-mcp-token: "bogus, <真token>"` 全部 **401** `{"ok":false,"error":"missing or wrong session token","code":"bad_token"}`，只有真 token 才是 200；一次性 ticket 换 token 的端点 `/ui/session` 第二次用同一 ticket 返回 **403** `bad_ticket`，无 Origin 或跨域 Origin 也 403 `bad_origin`。当时看到「伪造头仍 200」是因为在页面里手工 `fetch` —— `ui/shell.js:126-142` 的包装会用会话 token 覆盖任何调用方自带的同名 header（`headers.set(SESSION_HEADER, session.token)`），所以那次请求带的其实是真 token。token 校验本身是严格的。
- 其余鉴权正常：token 由一次性 ticket 换发、非 GET 必须带匹配 Origin、Host 必须等于 `127.0.0.1:<port>`、CSP 严格。
- 分享导出的包里**没有口令/连接信息**（只有 from/to/condition/note/status），符合页面说明。

## 五、性能观察

任何 MCP 工具调用在 Python 侧都是同步阻塞（`server/main.py:1331` FastMCP + 同步 `def`，`mcp/server/fastmcp/utilities/func_metadata.py:112-115` 直接调用而非 `asyncio.to_thread`）。一个 10 秒超时的 gauss 连接会阻塞整个 MCP 服务，期间 `/scenes`、`/relations`、`/schema` 全部排队（实测并发 3 个快请求全部 10326ms 返回）。`/health`、`/datasources`、`/tools`、`/audit` 不走 MCP，不受影响。另有约 10 秒的连接冷却（`the connection did not answer within 10s · 10 秒后可重试`）。

**已修复**：`server/main.py` 的 `_offload_blocking_tools()` 在 `mcp.run()` 之前把每个同步工具换成 `anyio.to_thread.run_sync` 包装（21 个全换），参数的 JSON schema 不变；`relations` / `scenes` / `save_catalog` 的写入改走 `server/store.py` 的 `write_document` + `document_lock`（mkstemp 唯一临时名 + `os.replace`），mutator 整体加锁。复测：`list_tables(trace-demo)` 10.5 秒期间 `list_datasources` **6ms** 返回（修复前 10232ms），HTTP 端点（8765）同样 5ms。并发写对照实验：8 线程 × 40 次 propose，加锁 320/320 全在，不加锁只剩 40 条。

## 六、为什么测试没抓到

| Bug | 盲区 |
| --- | --- |
| C（`[object Object]`） | `dev/render.test.mjs:1448` 的 fixture 把 `wouldReach` 写成**字符串** `'t_trans'`，与后端真实返回的对象形状不符 |
| D（搜索框崩） | `dev/render.test.mjs:1945` 只用正则匹配源码文本 `/remember\('graphQuery', setGraphQuery\)/`，不校验回调签名与 `TextInput` 契约一致 |
| A（数字恒 0） | `dev/mcp.test.mjs:128/139` 与 `dev/render.test.mjs:964-1026` 测了 `/bundle/preview`，但没断言渲染后的数字 |
| E（stages 缺失） | 后端有测试，**前端根本没有这个功能的测试**，因为入口就不存在 |
| B（已配置误报） | `inspectClients` 用真实用户配置文件做输入，测试里不会构造「command 是对象」这种脏数据 |

建议补的回归用例：①`wouldReach` 用对象 fixture 渲染；②关系图搜索框输入一个字断言 `graphQuery` 变化；③`/bundle/preview` 断言页面文本含正确条数；④`command` 为对象的 `.claude.json` 断言 `configured === false`。

---

## 附：本次调试未发现问题的部分（全部实测通过）

数据源列表（搜索/过滤/统计/分组/删除两步确认/批量选择）、新建数据源（6 种连接串解析、ssl、类型切换表单联动）、从 DBeaver 导入（4/4 解密、过滤、写盘）、关系图（7 条边、加条件、确认/拒绝/删除、置信度图例、代价阈值）、场景（新建/成员增删/业务键预览与 0-hit 拦截/删除）、追踪（真实成功 3ms、命中/深度/中断位置、缩放、场景外提示、「纳入本次追踪」）、接入其它客户端（6 个客户端、stdio 写入、launcher 文件真实生成）、运行时诊断（全字段、依赖清单、目录缓存、中断连接计数）、工具页（21/21、限值边界 `0`/`-5`/`abc`/`999999` 全部正确钳制）、审计日志（分页到底 56 行与 total 一致、时区说明）、分享（导出/下载/预览/导入/撤销全通）。

深色主题走 `prefers-color-scheme`、刷新后 tab 与各页选中状态正确保持（`localStorage['dsh-db-mcp:panel']`）、全程 **0 个未捕获 JS 异常**（除 BUG D 主动触发的那次）。
