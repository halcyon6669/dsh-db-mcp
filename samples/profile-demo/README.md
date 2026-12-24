# 数据画像关系发现示例

一个**没有任何数据库外键**的小型电商库：13 张表、10,101 行业务数据，19 条真实的父键引用。
关系图里的“按数据分析”只靠有界抽样和只读聚合，就能从数据中发现候选，并把值得深查的列对交给用户确认。

数据库文件：[commerce-demo.sqlite](commerce-demo.sqlite)。不需要下载或安装数据库，它是一个普通的 SQLite 文件。

## 直接看效果

![12 个数据画像候选及抽样证据](01-candidates.png)

每张候选卡都写清抽样行数、去重值、父表命中、缺失值、是否截断、查询次数和耗时。没有“置信度 98%”这类伪概率。

- **等级 B**：`order_items.order_id → orders.order_id`、`orders.customer_id → customers.customer_id` 等大表引用，抽到 500 行仍被截断、但命中的去重值全部有父记录，所以列为“需要全量确认”，不会自动升级成可信边。
- **等级 D**：`products.brand_id → brands.brand_id`、`products.category_id → categories.category_id` 等低基数枚举值，样本命中全部但仍只算弱信号，并标出方向不明确。
- **真实孤儿**：`support_tickets.customer_id` 和 `support_tickets.order_id` 的最后 60 条是遗留脏数据，因此样本中明确显示缺失 60 个值，而不是误报零孤儿。
- 所有结果都只是**候选**。验证、批准、拒绝仍走原来的审核边界，画像本身不会产生可追踪的信任。

## 看一次完整确认

点击“按数据分析”后，顶部会列出本次覆盖范围、未检查对数与需要全量确认的计划。计划只保留 120 秒，过期或重复使用会被拒绝。

![按数据分析后的摘要与待确认计划](02-profile-result.png)

点 `orders.customer_id → customers.customer_id` 旁的“执行全量确认”后，服务端才运行完整反连接检查：

![全量确认后该列对得到等级 A 证据，但仍为候选](03-full-check.png)

该列对显示“全量确认 · 等级 A，0 行子记录找不到父记录，覆盖完整”。它仍然只是候选，不会自动批准。

## 在自己的环境里跑

### 方式一：在 DSH 里查看

1. 打开 dsh-db-mcp 面板 → **新建数据源** → SQLite，数据库文件选择本目录的 `commerce-demo.sqlite`，保存。
2. 打开 **关系图**，选择该数据源，点击 **按数据分析**。
3. 截图使用 12 对的单次预算；默认预算更大。要完全复现，可在 `~/.dsh/db-mcp/settings.json` 里设置 `"profiling": {"maxPairs": 12}`。
4. 想重新演示，先点候选的 **拒绝** 或清除该演示数据源，重建临时库后再试；或者直接运行下面的独立预览。

### 方式二：一键独立预览

```powershell
node samples/profile-demo/serve.mjs
```

脚本会：

- 在系统临时目录建一份隔离的运行时，**不会读写**真实的 `~/.dsh/db-mcp` 数据源和关系；
- 借用已安装插件的 Python 环境（`~/.dsh/db-mcp/.venv`），所以请先在 DSH 里安装并打开一次面板；
- 自动写入本示例数据源，运行一次抽样画像，然后打印带临时票据的 `DEMO_URL`；
- 按 `Ctrl+C` 停止并清理进程。

端口被占用时可指定 `DEMO_PORT=8800`（PowerShell：`$env:DEMO_PORT=8800; node samples/profile-demo/serve.mjs`）。

## 重新生成数据库

需要 Node.js 22.5 或更高版本（使用内置 `node:sqlite`，无第三方依赖）：

```powershell
node samples/profile-demo/build.mjs
```

生成过程是确定性的：同样的种子算法每次产生完全相同的 13 张表和行数。

| 表 | 行数 | 说明 |
| --- | ---: | --- |
| `regions` | 5 | 地区 |
| `carriers` | 6 | 承运商 |
| `categories` | 12 | 商品分类 |
| `brands` | 6 | 品牌 |
| `suppliers` | 8 | 供应商 |
| `sales_reps` | 12 | 销售代表，引用地区 |
| `warehouses` | 12 | 仓库，引用地区 |
| `customers` | 320 | 客户，引用地区和销售代表 |
| `products` | 600 | 商品，引用分类、品牌、供应商 |
| `orders` | 1,800 | 订单，引用客户、销售代表、仓库、承运商 |
| `order_items` | 5,400 | 订单明细，引用订单、商品 |
| `shipments` | 1,500 | 发货，引用订单、承运商、仓库 |
| `support_tickets` | 420 | 工单，前 360 条引用真实客户和订单，后 60 条带遗留孤儿 ID |

数据库刻意**不声明任何 `FOREIGN KEY`**，也**不给这些引用列建唯一索引或唯一约束**；只有各表自己的单列自增主键。这是为了演示“数据库不告诉你关系时，数据画像能做什么、不能做什么”。

## 截图怎么来的

截图来自本目录的独立预览（`serve.mjs` 同款配置）：真实运行 `server/profiling.py` 的浅探和全量确认，经 `ui/server.mjs` 面板渲染，用 Playwright 在 1600×1100 视口截取；没有修改任何结果数据或样式。
