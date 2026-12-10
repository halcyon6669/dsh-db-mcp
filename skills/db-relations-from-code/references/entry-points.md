# The four entry points, in full

Exact signatures as of dsh-db-mcp 1.30.0. Read this when you need a parameter rather than a workflow.

## `discover_relations(datasource=None, schema=None)`

Imports the foreign keys the engine declares.

- **Reads** `engines.list_relations` → `relations.import_edges`.
- **Returns** `{ok, datasource, imported, updated, skipped, schema, total, truncated}`.
- **Keeps existing status.** A `confirmed` edge does not fall back to `pending` because it was discovered again. `imported` counts new edges, `updated` counts edges whose status or source changed, `skipped` counts the ones already present.
- **One schema per call.** A source with keys in several schemas is refused with the list of schemas rather than half-imported. Name the schema, or let a single-schema source answer itself.
- **Zero imported is a valid answer.** Engines without declared keys — or a schema where they were dropped — come back with nothing. That is the case `propose_relation` exists for, not a failure.

Run this first, always. It is one call, it costs nothing, and on a schema with real FKs it finishes the job.

## `mine_relations(datasource=None, schema=None, limit=20)`

Imports joins someone already typed, mined from this plugin's own `logs/audit.jsonl`.

- **Reads** `mining.candidates(audit.lines(), keys, include_anonymous=False, limit=limit)`, then orients each pair with `_orient` against the catalog.
- **Returns** `{ok, datasource, mined, ambiguous, imported, updated, skipped}`.
- **Everything arrives `pending`**, source `audit_mined`. Nothing is trusted on sight. A join the catalog declares is not relabelled, and a hand proposal is not downgraded.
- **Orientation is inferred, not read.** `a.id = b.a_id` says the columns are equal, not who owns whom. The side whose column is a primary key or a unique index becomes the parent (`to`); the other side is the child (`from`). A pair where neither side looks unique, or where both do, is reported under `ambiguous` and **not** added to the graph.
- **The schema question is asked late.** With nothing mined there is nothing to orient, so a multi-schema source is not stopped for a schema name it would not use.
- **No statement is ever run again**, and no row data is involved.

This is the cheapest source for a schema with no declared keys — but only after some joins have been run by hand. On a fresh datasource it returns `mined: 0`.

## `propose_relation(from_table, from_column, to_table, to_column, datasource=None, condition=None, note=None, from_schema=None, to_schema=None)`

Records a join the catalog does not know about. Starts out `pending`.

- **`from` holds the value; `to` is what it points at.** `orders.customer_id -> customers.id`, never the reverse. Backwards edges make the walker follow the graph the wrong way.
- **`condition`** is an extra predicate the join needs to be true — a status filter, a soft-delete flag. Stored with the edge and applied by the walker, so the trace builds the right `where` without a model in the loop.
- **`note`** is free text kept with the edge and shown by `list_edges`. Put the `file:line` here; it is what makes the edge reviewable by someone who was not in this conversation.
- **`from_schema` / `to_schema`** qualify the two ends. Omitting them keeps the edge unqualified, which is right for a single-schema source and ambiguous otherwise. `sales.customer` in `from_table` also works.
- **Idempotent per pair — but only when the qualification matches.** Proposing the same pair twice updates that one edge instead of adding a second, and reopens it if it had been `rejected`. Edge identity includes the schema: re-proposing `orders.customer_id -> customers.id` with `from_schema="public"` does **not** update an existing edge stored without schemas — it creates a second, `pending` edge alongside it. That is deliberate (the two really are different claims), but it is easy to trip over when you are only trying to fix a stale `note`. To correct the note on an existing edge, re-propose it with the *same* qualification it already has, and check `list_edges` afterwards for a duplicate you did not want.
- **Returns** `{ok, datasource, cost, edge, ...}` where `cost` is `relations.cost_of(edge)` → `{indexed, rowEstimate}`. Cost is measured at proposal time via `engines.column_cost`; if the datasource cannot be reached it comes back `{indexed: None, rowEstimate: None}` and a later trace fills it in.

There is **no batch form**. Seven edges is seven calls. Write them all out and run them together rather than one per turn.

## `feedback_relation(edge_id, verdict, reason=None, note=None, datasource=None, fanout=None, ms=None)`

Records what a trace step showed and moves the edge accordingly. `edge_id` comes from `list_edges` or from the `propose_relation` return.

| verdict | meaning | edge becomes |
|---|---|---|
| `ok` | the step returned the rows it should have | `confirmed` (→ `trusted` when the trust rule is met) |
| `too_many` | matched rows it should not have | `stale`, stops being walked |
| `missing` | a row that should have been reached was not | `stale` |
| `irrelevant` | the edge has nothing to do with this value | `rejected` — the blacklist; only re-proposing lifts it |
| `withdrawn` | take a confirmation back | `confirmed`/`trusted` → `pending`, confirmations restart at zero |

`reason` explains `too_many`:

- `wrong_column` — the column is not the key.
- `needs_condition` — the join is only true under a filter. Set it with `set_relation_condition`.
- `not_unique` — the reference column repeats, so one value has several parents.

`fanout` is the average number of rows the parent side matched; `ms` is how long that step took. Pass what the trace actually reported — trust is computed from measurements, not from the verdict alone. Whether the referenced column is indexed, whether it is unique, and how big the table is are read from the catalog here, so you do not supply them.

`withdrawn` on an edge that is not confirmed has nothing to withdraw and returns a `user_error`. Cost figures and timings survive a withdrawal — they measured the column, not the decision.

## `trace_by_key(value, datasource=None, entry_table=None, entry_column=None, max_depth=3, max_rows_per_table=20, direction="both", confirm_slow=None, scene=None)`

Follows one value across the joins the graph trusts. `max_depth` is clamped to 6, `max_rows_per_table` to 200.

**`direction` — parent → children is `down`.** `_follows` in `server/tracing.py` allows a hop off the `to` side (the referenced, one side) only in `down`/`both`, and a hop off the `from` side (the value-holding, many side) only in `up`/`both`. So `down` walks from a parent into the rows referencing it, `up` walks from a child to the row it names. The docstring in `server/main.py` said the reverse through 1.30.0; it has been corrected. Behavior is what counts.

Other parameters worth knowing:

- `entry_table`/`entry_column` skip the entry search. Naming a bare table that exists in several schemas reports `schema_ambiguous` with the candidates — pass `schema.table`.
- `confirm_slow` is a list of edge ids the user has agreed may scan. Never set it without asking: every approved step may read a whole table.
- `scene` restricts the walk to a saved table set; joins that would leave it are listed under `outside`.



From `server/relations.py`:

```
TRUST_CONFIRMS = 3     # ok-verdicts needed
TRUST_FANOUT   = 5.0   # average rows the parent side may match
SLOW_MS        = 200   # a step slower than this is not "cheap"
TIMING_WINDOW  = 5     # most recent timings considered
TRUST_SAMPLES  = 3     # timings needed before trust is decided on speed
PLACES_LIMIT   = 10    # file:line citations kept per edge
```

An edge reaches `trusted` when it has three confirmations, no rejection left, a fanout of 5 or less, and recent steps all faster than 200 ms. An index on the referenced column is a bonus, not a requirement — timing is what proves a step is cheap.

`trace_by_key` walks only `WALK_STATUSES = ("confirmed", "trusted")`. `pending` edges surface as hints and are not followed; `stale` and `rejected` are not walked either. The difference between `pending` and `stale` is the difference between "nobody has checked" and "someone checked and it failed".

## Related write tools

- `set_relation_condition(edge_id, condition=None, datasource=None)` — attach or clear the predicate. Clearing takes an empty or missing `condition`. **Setting a condition does not change the status**: a `stale` edge stays `stale` until a trace confirms it again, so adding a filter never silently re-enables a join that was rejected for a reason.
- `delete_edge(edge_id, datasource=None)` — remove a wrong join for good. Use it for typos. A join that is simply wrong gets `rejected` instead, so the same wrong join is not proposed again.
- `list_edges(datasource=None, status=None, source=None)` — the graph. `counts` always covers every status, so it stays useful while a filter is on. Each edge shows `from`/`to` with schema, status, source, confirmation count, fanout, and id.

## What was removed and why

`afc1467 relations: drop the source-tree scan` deleted the code-scanning path entirely: `scan_code_relations`, `server/sources.py`, `mining.statements_candidates`, `POST /relations/scan`, the panel's "Scan a project" button, and the `dev/mybatis.test.py` / `dev/sources.test.py` suites. The reasoning was that pointing at a repository is the agent's job, not the panel's.

What survived: `places` on each edge, `_carry_places`, and the `.dbmcp-edge-places` file. So an edge can still record where it was seen — up to `PLACES_LIMIT = 10` `file:line` entries — but nothing collects them automatically. That is what `note` and this skill's step 2 are for.
