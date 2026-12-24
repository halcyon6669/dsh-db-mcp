# Relation tool entry points

Exact MCP signatures for the current trust model. Statuses are `candidate`, `verified`, `approved`, `declared`, `stale` and `rejected`. Only `approved` and `declared` are walked automatically.

## `list_edges(datasource=None, status=None, source=None)`

Returns the graph plus `counts`, even when a filter is active. Each edge carries its directional endpoints (`from` is the child/value side, `to` is the referenced parent side), `status`, `source`, `id`, evidence/note, condition and cost/observation summaries.

- `status`: `candidate`, `verified`, `approved`, `declared`, `stale`, `rejected`.
- `source`: `fk`, `manual`, `inferred`, `audit_mined`, `imported`.

## `discover_relations(datasource=None, schema=None)`

Imports engine-declared foreign keys from the live catalog as walkable `declared` edges.

- Returns `{ok, datasource, imported, updated, skipped, schema, total, truncated}`.
- Existing human rejection is preserved. Rediscovery never overrides it.
- Multi-schema sources require a single `schema` per call; a schema with no FKs is a valid zero-import answer.
- Run this before hand-building joins: real foreign keys need no verification or approval.

## `mine_relations(datasource=None, schema=None, limit=20)`

Extracts SQL join suggestions from this plugin's `logs/audit.jsonl` (`execute_sql` and `explain_query` statements). Uses SQLGlot; handles explicit joins, legacy comma joins and positive `IN`/`EXISTS` equality evidence where extractable. It does not guess through `OR`, `NOT` or derived-table transformations.

- Returns `{ok, datasource, mined, ambiguous, imported, updated, skipped}`.
- New edges arrive as `candidate` with source `audit_mined` and bounded SQL provenance. Mining never approves, never promotes trust and never overrides human rejection.
- Orientation comes from catalog uniqueness: the unique/PK side is `to`, the other side is `from`. Both-unique or neither-unique pairs go to `ambiguous` and are not inserted.
- `limit` bounds highest-hit pairs considered. Multi-schema sources require `schema` when there is something to orient.
- Mined statements are leads, not proof. Check code and live data, then call `verify_relation`.

## `propose_relation(from_table, from_column, to_table, to_column, datasource=None, condition=None, note=None, from_schema=None, to_schema=None)`

Records or updates an explicit join suggestion as `candidate`.

- `from` holds the referencing value; `to` is the referenced key. `orders.customer_id -> customers.id`.
- `note`: cite `file:line` and any data proof; surfaced in the review UI.
- `from_schema` / `to_schema`: qualify both sides whenever schemas repeat. Re-proposing with different qualification creates a different claim.
- Same qualified pair updates the existing candidate; a new explicit proposal can reopen a previously rejected edge. Neither is approval.
- `condition`: only a predicate intrinsic to the reference (status/soft-delete/partition), not an ordinary report filter. `set_relation_condition` changes it later and withdraws any approval.
- Cost is measured from the catalog when possible: `indexed`, `rowEstimate`; unavailable fields may be `null`. This is a scan-risk signal, not proof of correctness.

## `verify_relation(edge_id, datasource=None)`

Server-side structural verification against live catalog metadata. Does not approve and does not query actual row overlap.

- Checks both endpoint tables/columns exist, SQL types are comparable, and the target column is a single-column primary or unique key.
- Stores a `verification` record with `valid`, `reasons`, column names/types, compatibility, uniqueness flags, timestamp, server provenance and optional note. Returns `{ok, datasource, valid, previousStatus, status, verification, edge}`.
- A valid candidate becomes `verified`; only a human can then approve it. Re-verifying a stale edge can return it to `verified`.
- An invalid result marks candidate/verified/approved/declared edges `stale` and clears approval.
- Composite keys are not accepted as proof of a single-row target. Not applicable to catalog-declared FKs unless rechecking an imported claim.

## `feedback_relation(edge_id, verdict, reason=None, note=None, datasource=None)`

Reports a bad walked edge. **It can only withdraw trust, never grant it.** No `fanout` or `ms` parameters: trace observations are recorded by the server.

| verdict | meaning | result |
|---|---|---|
| `ok` | rejected as confirmation shortcut | `user_error`; do not send it |
| `too_many` | matched rows it should not have | `stale`, stops being walked |
| `missing` | missed rows it should reach | `stale` |
| `irrelevant` | unrelated to this relationship | `rejected` blacklist; explicit new proposal required |
| `withdrawn` | take back approval/verification | approved → verified or candidate; verified → candidate |

`reason` explains `too_many`: `wrong_column`, `needs_condition`, `not_unique`. After changing a condition with `set_relation_condition`, an approved edge drops for fresh review; stale/rejected edges are never silently re-enabled.

## `set_relation_condition(edge_id, condition=None, datasource=None)`

Attach/clear an extra predicate applied by the walker. Changing the condition on an approved edge withdraws approval; re-check and have a human approve again. No silent re-enable of stale/rejected edges.

## `delete_edge(edge_id, datasource=None)`

Permanently removes an edge. Intended for typos, not disagreements: use `feedback_relation(verdict="irrelevant")` or human reject for a meaningful wrong claim so it is remembered. Rediscovery can re-import a catalog FK.

## `trace_by_key(value, datasource=None, entry_table=None, entry_column=None, max_depth=3, max_rows_per_table=20, direction="both", confirm_slow=None, scene=None)`

Walks `approved` and `declared` edges only. `direction="down"` goes from parent to referencing children; `"up"` goes from child to parent. Candidate/verified edges are hints, not walked. The in-process tracer records its own observations (hit, empty, invalid, error, timeout, bounded fanout/timing/row counts); positive traces never grant structural or human trust.

- `entry_table` can be schema-qualified; duplicate bare names return `schema_ambiguous` with choices.
- `confirm_slow` contains edge ids the user explicitly agreed may perform a potentially expensive scan. Do not set it on your own.
- `scene` restricts the walk to a saved table set; joins leaving it appear under `outside`.
- `max_depth` is clamped to 6; `max_rows_per_table` to 200.

## Cost and observation trust

Structural safety (columns/types/target uniqueness) comes solely from server catalog verification. Human approval is recorded only through the Host review panel/CLI for a verified edge. Runtime hit/empty samples, timing and fanout are observations, not correctness evidence, and never promote an edge. A real schema failure reported by the tracer can make a trusted edge stale; positive runtime samples cannot make it trusted.
