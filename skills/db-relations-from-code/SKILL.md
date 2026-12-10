---
name: db-relations-from-code
description: Build the join graph a dsh-db-mcp datasource needs when the database declares no foreign keys and the application never writes SQL joins (MyBatis, JPA entities, ORM relations, hand-written DAOs, single-table queries). Use whenever trace_by_key returns no_entry, schema_ambiguous, a one-step walk or an empty walk on a schema that clearly has relationships; whenever discover_relations imports 0 edges or mine_relations mines 0 joins; whenever the graph looks built but walks empty because every edge is still pending; or when the user asks how to get joins into the graph quickly — 加关系/补关系/建关系图/关系图是空的/没有外键/走不出数据/查不到下游. Covers telling a wrong direction or an ambiguous name apart from a missing edge, reading the source tree for candidates, proving each with orphan counts, qualifying both ends so a duplicate table name cannot resolve to the wrong schema, seeding the audit log to mine in bulk, and driving propose_relation + feedback_relation to trusted.
compatibility: The dsh-db-mcp plugin tools (list_datasources, list_tables, describe_table, execute_sql, explain_query, propose_relation, feedback_relation, list_edges, trace_by_key, mine_relations, set_relation_condition, delete_edge). Read access to the application source tree.
---

# Building a join graph from code plus data

A datasource with no declared foreign keys looks identical to a datasource with no relationships. `discover_relations` reads the engine catalog, finds nothing, and imports 0 edges — correctly, and uselessly. Meanwhile `trace_by_key` only walks `confirmed` and `trusted` edges, so the graph stays dark no matter how many joins the application obviously has.

The joins exist. They are just written down somewhere other than the catalog: an `@JoinColumn`, a MyBatis `<association>`, a `WHERE a.x = b.y` in a DAO, a field name that happens to match a primary key. This skill is about getting those into the graph **without guessing**, because a wrong join is worse than a missing one — it makes the walker return rows that answer a different question.

The shape of the work is: **read the code for candidates → prove each one against the data → propose the survivors → confirm them with a trace.** Skipping the proof step is what turns a relation graph into a source of confidently wrong answers.

## Which entry point to use

There are four ways an edge gets into the graph. They are not interchangeable, and knowing the difference saves a lot of flailing.

| Entry point | Where the edge comes from | Trust it starts with | Good for |
|---|---|---|---|
| `discover_relations` | Foreign keys the engine declares | `pending` | Schemas that actually have FKs. Run it first — it is one call and costs nothing. |
| `mine_relations` | Joins typed in this plugin's own `logs/audit.jsonl` — by you or by anyone before you | `pending` | Recovering joins someone already ran by hand, or seeding the log on purpose to harvest many at once. Orients child/parent from the catalog, so it only lands edges where one side is a single-column PK or unique index. |
| `propose_relation` | You, after reading code and checking data | `pending` | The main path for FK-less schemas. One call per edge, no batch form. |
| `feedback_relation` | The result of an actual trace step | `confirmed` (on `ok`) | Turning a pending edge into a walkable one. The only way an edge becomes walkable at all. |

All four produce `pending` edges except `feedback_relation`, and **`pending` edges are never walked**. A proposal you never confirm is a note to yourself, not a join. That is the single most common way this work gets left half-done — and on a real source it is common to find a graph with a dozen edges of which every single one is `pending`, which looks like a built graph and walks like an empty one.

There is also a fifth path, `import_bundle`, that moves a whole graph between environments. It is not an MCP tool and it does not help the first build, so it is out of scope here.

## Step 1: Find out what you are starting from

```python
list_datasources()                    # id, group, kind
list_tables(datasource="<id>")        # read `schemas` — a source can hold several
list_edges(datasource="<id>")         # counts by status, plus every edge
```

If `discover_relations` has not been run on this datasource, run it before anything else — on a schema with real FKs it finishes the job in one call, and on a schema without them it tells you so in one call.

On a source with more than one schema, `discover_relations` and `mine_relations` both refuse unless you name the schema. That refusal is deliberate: a graph missing two thirds of its keys is indistinguishable from a schema that has none. Walk each schema separately.

Note the edge id format while you are in `list_edges`: `from_schema.from_table.from_column -> to_schema.to_table.to_column`, and an id like `e_db420f`. `feedback_relation` takes that id and nothing else, so collect them as you go — re-deriving one later means re-reading the graph.

### Rule out the two cheap causes of "it only walks one step"

Before reading a line of code, separate *the edge is missing* from *the edge is fine and the question was asked wrong*. Both look identical from the outside, and only one of them needs step 2.

- **Wrong `direction`.** `up` from `customers` returns the customer row and nothing else — a perfect one-step trace on a graph that is entirely correct. The walker's sense is data flow: `down` leaves the parent for the rows that reference it, `up` leaves a child for the row it names. When the user reports a one-step walk, reproduce it in both directions before concluding an edge is absent. This is worth saying out loud to the user, because "one step" reads like a broken graph and is the single most common false alarm here.
- **Ambiguous bare table name.** A name that exists in two schemas is refused rather than guessed. Newer builds report `schema_ambiguous` with the candidates; older ones said `no_entry`, which read like "that value is not in the database". One `list_tables` tells you whether the name repeats.

The shape of the symptom tells you which you have. A one-step trace whose single step is the entry table itself is almost always one of these two. A trace that reaches a second table and then stops is the real thing: the edge after it is missing or pending.

## Step 2: Read the code for candidates

The goal here is a **list of `(from_table, from_column) -> (to_table, to_column)` candidates**, each with a `file:line` you can cite. Nothing more. Do not try to decide which ones are real yet — that is what step 3 is for, and doing it here means doing it twice.

Where the joins hide, roughly in order of how much they tell you:

- **ORM annotations.** `@JoinColumn(name="customer_id")`, `@ManyToOne`, `@OneToMany(mappedBy=...)`, `@OneToOne`, `@JoinTable`. These name both sides explicitly.
- **MyBatis XML.** `<association column="customer_id" select="..."/>`, `<collection ofType="...">`, and hand-written `<select>` with a `WHERE ... = ...` across two tables.
- **Entity / model definitions.** A field `private Long customerId;` on an `Order` class is a claim that `orders.customer_id` points at `customers`. The class name gives you the target table, the field gives you the column.
- **Repository / DAO methods.** `findByCustomerId`, `selectByOrderId` — the `By` clause names a column that is almost always a reference.
- **Raw SQL anywhere.** Grep for `JOIN`, `= #{`, `WHERE`. In a codebase that "does not use joins", this usually still turns up a few in reporting queries.

A grep sweep is worth more than a careful read of any single file:

```
grep -rn "@JoinColumn|@ManyToOne|@OneToMany|<association|<collection" --include=*.java --include=*.xml
grep -rn "join\s" -i --include=*.xml --include=*.sql
```

What you are looking for is the *pair*: a column on one side and a table it plausibly points at. A field named `status` is not a reference. A field named `customerId` almost certainly is.

**Direction matters and the code does not always say it.** `from` is the side holding the value (the many side, the child); `to` is the side being pointed at (the one side, the parent). `orders.customer_id -> customers.id`, never the reverse. If you get this backwards the walker will follow the graph in the wrong direction and the trace will look like it broke.

## Step 3: Prove each candidate against the data

This is the step that makes the difference between a graph that answers questions and a graph that lies. It is also the step that gets skipped.

For each candidate, run two cheap queries:

```sql
-- 1. Does the child column actually hold values that exist on the parent side?
SELECT count(*) AS matched
FROM orders o JOIN customers c ON o.customer_id = c.id;

-- 2. Are there orphans — values in the child that match nothing?
SELECT count(*) AS orphans
FROM orders o LEFT JOIN customers c ON o.customer_id = c.id
WHERE o.customer_id IS NOT NULL AND c.id IS NULL;
```

What the numbers mean:

- **All rows match, zero orphans** — a real reference. Propose it and expect the trace to confirm it on the first try.
- **Some orphans, mostly matching** — still a real reference, just without enforcement. Common in exactly the databases this skill is for. Propose it; expect `too_many` only if the *parent* side is not unique, which is a different problem (see below).
- **Nothing matches** — either the direction is wrong, or the column is not a reference at all (an enum, a code, a free-text id from another system). Do not propose it. Try swapping the sides before giving up on the column entirely.
- **The parent side repeats** — `orders.customer_id = customers.id` where `customers.id` is not unique means one child row has several parents. That is not a join, it is a fan-out, and the walker will report rows that are not answers. Either find the real key or attach a condition.

For a schema with many candidates, one query answers all of them at once:

```sql
SELECT 'orders.customer_id' AS edge,
       sum(CASE WHEN c.id IS NULL AND o.customer_id IS NOT NULL THEN 1 ELSE 0 END) AS orphans,
       count(*) AS total
FROM orders o LEFT JOIN customers c ON o.customer_id = c.id
UNION ALL
SELECT 'order_items.order_id',
       sum(CASE WHEN o.id IS NULL AND i.order_id IS NOT NULL THEN 1 ELSE 0 END),
       count(*)
FROM order_items i LEFT JOIN orders o ON i.order_id = o.id;
```

Use `sum(CASE WHEN … THEN 1 ELSE 0 END)`, not `count(*) FILTER (WHERE …)`. The `FILTER` form is PostgreSQL 9.4+ and fails outright on openGauss 5.0 (and on MySQL, which has no such clause), and half the datasources this plugin serves are one of those. The `CASE` form works everywhere.

Run it once, get a table of orphans-vs-total, and you have a defensible answer for every candidate before a single edge is written. Report this table to the user — it is the evidence that the graph is real.

Two things worth checking while you are in the data, because they decide how the trace will behave later:

- **Is the referenced column indexed?** `propose_relation` returns `cost.indexed` and `cost.rowEstimate` for free. On an unindexed column of a large table the trace will stop and ask before scanning — that is the `needs_confirm` / `confirm_slow` path, and it is worth knowing which of your edges will hit it.
- **Is the table big enough to matter?** A missing index on 500 rows is fine. On 5 million rows it is the difference between a trace and a timeout.

## Step 4: Propose the survivors

One call per edge. There is no batch form — `propose_relation` takes exactly one `from`/`to` pair, so seven edges is seven calls. Write them out and run them together rather than one per turn.

```python
propose_relation(
    from_table="orders", from_column="customer_id",
    to_table="customers", to_column="id",
    datasource="<id>",
    note="src/main/java/demo/Order.java:31 @JoinColumn(name=\"customer_id\")",
)
```

- **Always pass `note`.** Put the `file:line` there. It is what makes the edge reviewable later by someone who was not in this conversation, and it is what the panel's search box finds. A graph of bare edges is a graph nobody can maintain.
- **Pass `from_schema`/`to_schema` whenever more than one schema holds the table name — and check rather than assume.** An unqualified edge resolves against whatever schema the walk happens to be standing in. On a source where `customer` and `sales_order` exist in both `sales` and `archive`, an unqualified edge either fails with `relation "ops"."sales_order" does not exist`, or — far worse — quietly returns the other schema's rows with no warning at all. See "The qualification trap" below.
- **Pass `condition` when the join only holds under a filter** — a status, a soft-delete flag, a partition. It is stored with the edge and applied by the walker, so the trace builds the right `where` without a model in the loop. Be careful to distinguish this from an ordinary query filter: a `WHERE status = 'PAID'` inside a reporting query is that query's business, not a property of the join. Hanging it on the edge makes every later walk silently drop unpaid orders, which is a wrong answer that looks like a right one. Only add a condition when the *reference itself* is conditional.
- **Proposing the same pair twice updates that edge** instead of adding a second one, and reopens it if it had been rejected. So a re-run is safe — *as long as the qualification matches*. Edge identity includes the schema, so re-proposing with `from_schema="public"` against an edge stored without schemas creates a second `pending` edge rather than updating the first. If you are only fixing a stale `note`, re-propose with the same qualification the edge already has and check `list_edges` for a duplicate afterwards.

The call returns the edge with its new id. Collect those ids; step 5 needs them.

### The qualification trap

This is the failure mode most likely to waste an afternoon, because two of its three faces do not look like a bug.

If the schema holds `sales.customer` and `archive.customer` and you propose `sales_order.customer_id -> customer.id` without schemas, the walker has to guess. What you get depends on where the walk entered:

1. **A hard error** — `relation "ops"."sales_order" does not exist`, because the unqualified name was prefixed with the child's schema.
2. **A different hard error** — `column "parent_id" does not exist`, because `public.ticket` has that column and `archive.ticket` does not.
3. **Silence, and wrong rows.** The edge happens to resolve inside one schema, the walk completes, and it returns another tenant's data. No warning, no error. This is the one that damages a conclusion.

Telling them apart is the point of step 3: two schemas whose `customer` ids both start at 1 will pass any "does the value exist" check. Only the orphan count distinguishes `sales.sales_order.customer_id -> sales.customer.id` (0 orphans out of 30) from `-> archive.customer.id` (15 orphans out of 30).

So: `list_tables` first and read the `schemas` list. If any table you are joining appears in more than one schema, qualify **both** ends. On a source where nothing repeats, unqualified edges are fine and adding schemas is only cosmetic.

### Seeding the log to mine in bulk

`mine_relations` reads the plugin's own audit log, so it normally has nothing to offer on a fresh datasource. But the log records every `execute_sql` and `explain_query` — which means you can *put* joins in it deliberately:

```python
explain_query(
    datasource="<id>",
    sql="select 1 from order_items i join orders o on i.order_id = o.id "
        "join customers c on o.customer_id = c.id",
)
mine_relations(datasource="<id>", limit=50)
```

One `EXPLAIN` — planned, never executed, safe on a read-only or production source — and then one `mine_relations` call turns the whole joined statement into edges. This is the closest thing to a batch form the plugin has, and on a schema with dozens of candidate joins it beats N `propose_relation` calls.

Three caveats, all of which bite:

- **The edges arrive `pending` and unqualified**, with `note` set to `mined from N statement(s)`. If you already proposed a qualified edge for the same pair, mining adds a *second*, unqualified edge alongside it rather than merging — and the unqualified one is the one that will misresolve on a multi-schema source. Either mine first and then fix up the edges, or propose qualified edges and delete the mined duplicates.
- **Only equalities between two qualified columns are read.** `on order_id = id` with no table qualifier is dropped. Write `i.order_id = o.id`.
- **Orientation is inferred from uniqueness**, and a pair where both sides or neither side is a single-column PK/unique index is reported under `ambiguous` and not added. Composite keys count as not unique. Those pairs need `propose_relation` by hand.

Mined edges are candidates, not findings — they came from a statement someone typed, which is evidence that someone believed the join, not proof that it holds. Run step 3's orphan query on them like any other candidate.

**On a multi-schema source, do not bulk-mine.** This is the one operation here that can quietly make a graph worse. The miner orients edges from the catalog and reads every equality it finds, including ones from your own introspection queries against `pg_catalog` and `information_schema`. On a source with several schemas it reliably produces edges that are unqualified, oriented backwards, or between two tables that share nothing but a column name — a measured run on an eight-schema source turned 33 mined joins into 12 new edges of which essentially all were junk. Deleting them afterwards is not the fix; not creating them is. If you must mine such a source, pin `schema=`, pass a small `limit`, `list_edges` the result, and confirm each edge individually before it is walked. On a single-schema source the risk is much lower and bulk mining is usually fine.

## Step 5: Confirm, and confirm again

A `pending` edge is invisible to `trace_by_key`. Three confirmations from `ok` traces make it `trusted`, which is what lets a later walk follow it without asking.

The cheap way to confirm is to **use the graph**: run `trace_by_key` from the parent side with a value you know exists, and every step that comes back with rows is evidence. Then call `feedback_relation(edge_id=..., verdict="ok", fanout=<rows matched>, ms=<step time>)` with the numbers the trace actually reported. Pass real `fanout` and `ms` — trust is computed from measurements, not from the verdict alone.

The verdict vocabulary, and when each is right:

- `ok` — the step returned the rows it should have. The only verdict that confirms.
- `too_many` — the step matched rows it should not have. Use `reason="wrong_column"` if the column is not the key, `reason="needs_condition"` if it is only true under a filter (then `set_relation_condition`), `reason="not_unique"` if the reference column repeats. The edge becomes `stale` and stops being walked.
- `missing` — a row that should have been reached was not. Also `stale`.
- `irrelevant` — the edge has nothing to do with this value. The edge becomes `rejected`, which is the blacklist; only proposing it again lifts it.
- `withdrawn` — take a confirmation back, for when a click said the wrong thing. A `confirmed` or `trusted` edge returns to `pending` and its run of confirmations restarts from zero.

`stale` and `pending` are both "not walked", but they mean different things: `pending` is "nobody has checked", `stale` is "someone checked and it failed". Fixing a `stale` edge means fixing the edge or its condition, then confirming again.

## Step 6: Prove the graph works

Do not call this done because the edges exist. Call it done when a trace crosses them:

```python
trace_by_key(value="<a real parent id>", entry_table="customers", direction="down", datasource="<id>")
```

**Get `direction` right, because the names read backwards from what most people expect.** The walker's sense is: `down` leaves the parent and follows the foreign keys to the rows that reference it — the direction data flows. `up` leaves a child and goes to the row it names. So standing on `customers` and wanting its orders is `down`; standing on `orders` and wanting the customer is `up`. Getting this wrong produces a one-step trace that looks like a broken graph. (The tool's own docstring said the opposite until 1.30.0 and has since been corrected — if you are on an older build, trust the behavior: parent → children is `down`.)

What a healthy result looks like: several `table(s) hit`, each step naming `schema.table.column` with a row count and the edge's status, and the steps arriving in the order you predicted from the code. What a broken result looks like, and what it means:

- `no_entry` on a bare table name that exists in two schemas — the name is ambiguous. The trace now reports `schema_ambiguous` with the candidates and the qualified spellings; pass `schema.table` instead. (Older builds reported `no_entry` here, which read like "the value is not in the database". It was not.)
- A step with `0 row(s)` where you expected rows — the join condition is wrong, or the direction is. Re-run the proof query from step 3 on that pair.
- A step that stopped with `needs_confirm` — an unindexed target on a big table. That is the cost guard, not a failure. Confirm it with the user before passing `confirm_slow`.
- A table appearing once when you expected it twice — the walker reads each table at most once; the rows came from upstream. Not a bug.

## What to tell the user

The deliverable is not "I added seven edges". It is:

1. **The candidate table** — every join you found, with `file:line`, and the orphans/total numbers that decided it.
2. **Which ones you proposed and which you dropped**, with the reason for each drop. A dropped candidate with a reason is worth as much as a proposed one.
3. **The trace that crosses them**, showing the graph answers the question it was built for.

If some candidates had to be dropped as unresolvable, say so plainly. A graph with five honest edges and two known gaps is more useful than one with seven edges where two are guesses — the guesses will silently corrupt every future answer, and nobody will know which two.

One more thing worth reporting, because it is invisible from inside the graph: **how many edges were already there and dead.** If you find a source whose graph has thirteen edges and all thirteen are `pending`, the user has been running traces against what looked like a built graph and was in fact an empty one. Say so — it explains symptoms they may have blamed on the data.

## Reference

`references/entry-points.md` — the four entry points in full: exact parameters, what each returns, the trust state machine, and the cost fields. Read it when you need a signature rather than a workflow.
