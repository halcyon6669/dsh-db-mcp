---
name: db-relations-from-code
description: Build a trustworthy join graph for a dsh-db-mcp datasource whose database declares no foreign keys, when joins live in MyBatis/JPA/ORM code or hand-written SQL, or when column overlap in the data itself is the available evidence. Use when trace_by_key returns no_entry, schema_ambiguous, a short walk or no walk; when discover_relations imports 0 edges; when mine_relations finds no joins; when edges exist only as candidate/verified; or when the user asks to add, repair or discover relations. Distinguishes candidates, server checks, human approval, runtime failures, data profiles and independent data proof; covers reading source code, safe profiling, orphan checks, schema qualification and walk verification.
compatibility: The dsh-db-mcp plugin tools (list_datasources, list_tables, describe_table, execute_sql, explain_query, list_edges, discover_relations, mine_relations, profile_relations, propose_relation, verify_relation, set_relation_condition, feedback_relation, delete_edge, trace_by_key). Read access to the application source tree. A human must approve edges in the relation review panel and must explicitly request every full confirmation scan.
---

# Building a join graph from code, data and human review

A datasource with no declared foreign keys looks identical to one with no relationships. `discover_relations` imports real foreign keys as `declared`; on an FK-less schema it correctly imports zero. The joins still exist in ORM annotations, MyBatis XML, entity fields or SQL. Your job is to find candidates, check them against code, live data and catalog, and hand the evidence to a human. A wrong join is worse than a missing one.

## Status model

| Status | Meaning | Walked by `trace_by_key`? |
|---|---|---|
| `declared` | Database foreign key imported by `discover_relations` | Yes |
| `candidate` | Untrusted proposal or audit-mined suggestion | No |
| `verified` | `verify_relation` passed against the live catalog | No |
| `approved` | A human approved a verified edge in the review panel | Yes |
| `stale` | Failed verification or reported as a bad join; approval cleared | No |
| `rejected` | Human blacklist; a new explicit proposal is required to reopen | No |

Exact signatures and storage fields are in [references/entry-points.md](references/entry-points.md).

`trace_by_key` only walks `declared` and `approved` edges. `ok` is **not** a `feedback_relation` verdict and repeated traces do not promote an edge: the server records runtime observations itself. MCP callers cannot approve edges. `feedback_relation` only withdraws trust when a walked join misbehaves.

## 1. Check what exists first

```python
list_datasources()
list_tables(datasource="<id>")   # read `schemas`; a source may contain several
list_edges(datasource="<id>")    # counts plus endpoints, status, source, evidence, cost
```

Run `discover_relations(datasource="<id>")` first. If the datasource has multiple schemas it may require `schema="..."`; check each schema deliberately rather than accepting a partial graph. Real FKs arrive immediately as walkable `declared` edges and need no approval.

If no FKs exist and the data is accessible, the model can start a **bounded shallow profile** without reading application code:

```python
profile_relations(datasource="<id>", limit=20)
```

It ranks type-compatible pairs with a single-column key on the parent, records aggregate sample evidence (`source: profiled`, still `candidate`, never verified or approved), and stores no raw values. Grades mean: A complete key with zero orphans; B bounded sample with no misses; C too little data or inconclusive; D misses or low-information columns. Some results include `needsConfirm` entries with an opaque `probeId`. Show that list to the human and let them choose; call `profile_relations(datasource="<id>", confirm=["<probeId>"])` only after they explicitly ask for that full anti-join. Never pass a probe ID proactively or treat sample evidence as approval. If code/mappers are available, still use them to corroborate the pair and its direction. For the equivalent visual workflow, open **Relation Graph → Profile data**, and use **Run full check** on one pending pair.

Before reading code, rule out query-shape mistakes:

- **Direction is data flow.** `down` leaves the parent for referencing child rows; `up` leaves a child for the parent row it names. Standing on `customers` and wanting orders is `down`.
- **Ambiguous bare tables.** If two schemas hold a table name, pass `schema.table`; `schema_ambiguous` lists the candidates. Never guess which tenant or schema was meant.
- A walk stopping after a second table usually means the next edge is missing, `candidate`, `verified`, stale or rejected. Inspect `list_edges` before changing anything.

## 2. Find candidate joins in code

Produce `(from_table.from_column) -> (to_table.to_column)` candidates with a `file:line` citation. `from` is the child/many side holding the value; `to` is the parent/one side being pointed at. `orders.customer_id -> customers.id`, never the reverse.

Useful places to look:

- JPA/ORM annotations: `@JoinColumn`, `@ManyToOne`, `@OneToMany`, `@OneToOne`, `@JoinTable`.
- MyBatis XML: `<association>`, `<collection>`, nested selects and multi-table `<select>` statements.
- Entities/models: `customerId` on `Order` suggests `orders.customer_id -> customers.id`; verify the actual table and column names from mappings.
- DAO/repository query methods and raw SQL (`.xml`, `.sql`, mapper annotations).
- Existing `mine_relations` results extracted from audit-log SQL; these are still only candidates.

Typical sweeps:

```sh
grep -rn "@JoinColumn\|@ManyToOne\|@OneToMany\|@OneToOne\|<association\|<collection" --include=*.java --include=*.xml
grep -rni "join[[:space:]]" --include=*.xml --include=*.sql
```

Names such as `status` or `code` are not automatically references. Tables/columns must exist in the real datasource; check mappings, aliases, composite keys and multi-tenant schemas.

## 3. Prove candidates before proposing them

Structural validity and semantic truth are different. `verify_relation` checks the catalog, not whether the rows agree. Check the data with read-only SQL where row data is reachable. Run separate aggregate queries rather than mixing aliases from several joins.

```sql
-- Child rows with a non-null key: how many find a parent, how many are orphans?
SELECT count(*) AS total,
       sum(CASE WHEN p.id IS NULL THEN 1 ELSE 0 END) AS orphans
FROM orders o
LEFT JOIN customers p ON o.customer_id = p.id
WHERE o.customer_id IS NOT NULL;
```

Read the numbers:

- zero orphans with matching rows strongly supports the join;
- some orphans can still be a real unenforced reference, but investigate rather than hiding it;
- no matches usually means wrong column, wrong direction or a non-reference;
- a repeating parent key means fan-out, not a one-row relationship. Composite keys are not proved unique by `verify_relation` and usually need a human-designed condition or must be left alone.

Use `sum(CASE WHEN ... THEN 1 ELSE 0 END)` for portability. `count(*) FILTER (WHERE ...)` fails on openGauss 5.0 and MySQL. Report orphan/total counts and sample caveats to the user. If you cannot access row data, say so: verification then covers structure only.

Also inspect cost. `propose_relation` returns index/row-estimate information when available. A missing index on a tiny table may be harmless; on a large table the walker may pause at `needs_confirm`. Only pass `confirm_slow` after the user agrees to a potentially expensive scan.

## 4. Propose, then structurally verify

```python
propose_relation(
    from_table="orders", from_column="customer_id",
    to_table="customers", to_column="id",
    datasource="<id>",
    note="src/main/java/demo/Order.java:31 @JoinColumn(name=\"customer_id\")",
    # qualify both endpoints whenever table names repeat or multiple schemas matter
    # from_schema="sales", to_schema="sales",
)
```

- Always include the `file:line` evidence in `note`; you may also cite the independent orphan query in your report.
- Qualify both ends on multi-schema sources. Unqualified edges resolve against whichever schema the walk reaches and can silently read the wrong table.
- Pass `condition` only when the reference itself is conditional (status, soft-delete flag, partition). Do not encode an ordinary report's `WHERE` as part of the relationship: every later walk would silently inherit it.
- Proposing the same qualified pair again updates that edge; it is not an approval. A previously rejected edge can be reopened by an explicit new proposal, so do not use proposals to bypass a human rejection.

Then run the server check:

```python
verify_relation(edge_id="<returned id>", datasource="<id>")
```

`verify_relation` reads both endpoint tables live and records `verification`: columns exist, types are comparable, and the target column is a single-column PK or unique key. A pass can make a candidate `verified`. A failure makes it `stale` and returns reasons. Never edit relation storage directly to force a pass; fix the endpoint, mapping or choice of candidate, then propose/re-verify.

`mine_relations` seeds suggestions from SQL in the audit log (`execute_sql` and `explain_query`) using SQLGlot. It extracts explicit joins and positive equality predicates, orients by catalog uniqueness and returns ambiguous pairs unresolved. It never grants trust, never approves, never overrides rejection. Legacy comma joins and `IN`/`EXISTS` may produce candidates; `OR`/`NOT` and derived tables do not become guessed joins. Check each suggestion against code/data like any other proposal before `verify_relation`.

## 5. Hand verified edges to a human for approval

A `verified` edge is still not walked. In the dsh-db-mcp **关系图 / Relation Graph** panel, the user reviews each edge's endpoints, source, note, server verification and cost, then explicitly approves or rejects it. Provide a concise review list: candidate table, evidence `file:line`, orphan/total numbers, verification result, and any risks (nullable keys, unindexed target, condition). Do not claim the graph is live until approval is recorded.

Ask the user to approve the verified candidates in the panel. If they want only database-declared joins, leave non-approved candidates unwalked. `approved` edges alone join `declared` FKs on automatic walks. Never invent a reviewer identity or claim that `verify_relation`, `feedback_relation(verdict="ok")` or repeated traces approves an edge; those paths cannot approve it.

## 6. Observe real walks and respond to failures

After approval, verify with a real key in the correct direction:

```python
trace_by_key(value="<real parent id>", entry_table="customers", direction="down", datasource="<id>")
```

A healthy trace reaches the expected tables in order with row counts/statuses. The server records runtime observations (hit, empty, invalid, error, timeout) with bounded counts/timings; callers do not submit fanout or timing claims. Positive hits do not manufacture verification or approval. `needs_confirm` is the expensive-scan guard, not proof the join is wrong.

If a walked approved edge misbehaves, withdraw trust with `feedback_relation(edge_id=..., verdict=..., reason=...)`:

- `too_many`: rows that should not match. Use `reason="wrong_column"`, `reason="needs_condition"` (fix condition with `set_relation_condition`, which also withdraws approval for re-review), or `reason="not_unique"`. The edge becomes `stale`.
- `missing`: expected rows were not reached. The edge becomes `stale`.
- `irrelevant`: the edge has nothing to do with the relationship. The edge becomes `rejected` (blacklist) until a new explicit proposal.
- `withdrawn`: take back approval/verification without declaring the schema wrong. Approved → verified or candidate; verified → candidate.
- `ok` is rejected as a confirmation shortcut. Do not call it; real trace observations are server-recorded.

`stale` means fix or recheck before another human approval. `rejected` is deliberate memory of a decision. Use `delete_edge` only for a typo/throwaway edge no verdict describes; `discover_relations` can re-import something the catalog still declares.

## 7. Report the result

Do not report “done” merely because rows were inserted. Return:

1. candidate joins with `file:line`;
2. independent orphan/total evidence where available, including inconclusive cases;
3. for each edge: current status, `verify_relation` result and any qualification/condition;
4. which verified edges still await human approval in the review panel;
5. once approved, a real trace crossing the edges, and any `needs_confirm` or failed steps still unresolved.

A dropped candidate with a clear reason is as valuable as an approved one.
