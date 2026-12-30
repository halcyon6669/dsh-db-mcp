"""Bounded, read-only data profiles that suggest join candidates.

Profiles are observations, never trust. They are computed with strict typed
bindings, keep raw values only in process memory, and are attached to local
edges by ``relations.record_profile``. Deep anti-joins run only for the opaque
probe ids returned by a previous bounded run and explicitly confirmed by the
caller.
"""
from __future__ import annotations

import hashlib
import math
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as day_time, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import engines
import relations
import store


_PENDING: dict[str, dict] = {}
_PENDING_LOCK = threading.Lock()
_PENDING_MAX = 256

_TEXT_TYPES = {
    "CHAR", "CHARACTER", "CHARACTER VARYING", "CHAR VARYING", "VARCHAR", "VARCHAR2",
    "NVARCHAR", "NVARCHAR2", "NCHAR", "NATIONAL CHAR", "NATIONAL CHARACTER",
    "NATIONAL CHARACTER VARYING", "TEXT", "TINYTEXT", "MEDIUMTEXT", "LONGTEXT",
    "CITEXT", "BPCHAR", "STRING",
}
_NUMBER_TYPES = {
    "TINYINT", "SMALLINT", "MEDIUMINT", "INT", "INTEGER", "BIGINT", "INT2", "INT4",
    "INT8", "SERIAL", "SERIAL2", "SERIAL4", "SERIAL8", "SMALLSERIAL", "BIGSERIAL",
    "DECIMAL", "NUMERIC", "DEC", "FIXED", "REAL", "DOUBLE", "DOUBLE PRECISION",
    "FLOAT", "FLOAT4", "FLOAT8",
}
_TEMPORAL_TYPES = {
    "DATE", "TIME", "TIMETZ", "TIMESTAMP", "TIMESTAMPTZ", "DATETIME",
    "TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITHOUT TIME ZONE",
}
_BOOLEAN_TYPES = {"BOOLEAN", "BOOL"}
_UUID_TYPES = {"UUID"}
_FLAGS = ("commonDomain", "directionAmbiguous")


class _Inconclusive(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _Column:
    schema: str | None
    table: str
    column: str
    type_name: str
    family: str

    def endpoint(self) -> tuple[str | None, str, str]:
        return (self.schema, self.table, self.column)

    def endpoint_dict(self) -> dict:
        result = {"table": self.table, "column": self.column}
        if self.schema:
            result["schema"] = self.schema
        return result


@dataclass(frozen=True)
class _Pair:
    parent: _Column
    child: _Column
    score: int
    indexed: bool
    parent_primary: bool


def _now_iso(stamp: datetime | None = None) -> str:
    stamp = stamp or datetime.now(timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{stamp.microsecond // 1000:03d}Z"


def _family(type_name) -> str | None:
    """Scalar families only; LOB, JSON, XML, binary, arrays and unknown skip."""
    if not isinstance(type_name, str) or not type_name.strip():
        return None
    base = " ".join(type_name.split("(")[0].replace(")", " ").split()).upper()
    for modifier in (" UNSIGNED", " SIGNED", " ZEROFILL"):
        base = base.replace(modifier, "")
    base = base.strip()
    if base in _TEXT_TYPES:
        return "text"
    if base in _NUMBER_TYPES:
        return "number"
    if base in _TEMPORAL_TYPES:
        return "temporal"
    if base in _BOOLEAN_TYPES:
        return "boolean"
    if base in _UUID_TYPES:
        return "uuid"
    return None


def _column_map(info: dict) -> dict[str, dict]:
    return {
        str(column.get("name")).casefold(): column
        for column in info.get("columns") or []
        if column.get("name")
    }


def _single_unique(index: dict, columns: dict[str, dict]) -> _Column | None:
    if not index.get("unique") or not engines.usable_index(index):
        return None
    names = [name for name in (index.get("columns") or []) if name]
    if len(names) != 1:
        return None
    raw = columns.get(str(names[0]).casefold())
    if not raw:
        return None
    family = _family(raw.get("type"))
    return _Column(None, "", str(raw.get("name")), str(raw.get("type") or ""), family) if family else None


def _keys_of(info: dict) -> tuple[list[tuple[str, str, bool]], set[str]]:
    """Eligible parent keys as (column, family, isPrimary) plus indexed columns."""
    columns = _column_map(info)
    keys: list[tuple[str, str, bool]] = []
    seen: set[str] = set()
    primary = [name for name in (info.get("primaryKey") or []) if name]
    if len(primary) == 1:
        raw = columns.get(str(primary[0]).casefold())
        family = _family(raw.get("type")) if raw else None
        if raw and family:
            keys.append((str(raw.get("name")), family, True))
            seen.add(str(raw.get("name")).casefold())
    for index in info.get("indexes") or []:
        raw = _single_unique(index, columns)
        if raw is None:
            continue
        folded = raw.column.casefold()
        if folded not in seen:
            keys.append((raw.column, raw.family, False))
            seen.add(folded)
    indexed = {str(name).casefold() for name in primary if name}
    for index in info.get("indexes") or []:
        if not engines.usable_index(index):
            continue
        names = [name for name in (index.get("columns") or []) if name]
        if names:
            indexed.add(str(names[0]).casefold())
    return keys, indexed


def _normalized_name(name: str) -> str:
    return "".join(ch for ch in str(name).casefold() if ch.isalnum())


def _singular(table: str) -> str:
    text = str(table).casefold()
    if text.endswith("ies") and len(text) > 3:
        return text[:-3] + "y"
    if text.endswith("es") and len(text) > 3:
        return text[:-2]
    if text.endswith("s") and len(text) > 2:
        return text[:-1]
    return text


def _name_score(parent: _Column, child: _Column, indexed: bool, primary: bool) -> int:
    pcol = str(parent.column).casefold()
    ccol = str(child.column).casefold()
    ptable = _singular(parent.table)
    compact = _normalized_name(ccol)
    score = 0
    generic = pcol in ("id", "key", "no", "code", "uuid", "uid", "pk")
    if pcol == ccol and not generic:
        # Two unrelated tables both naming their surrogate key `id` is weak
        # evidence. A descriptive shared name is much stronger.
        score += 4
    if compact in {ptable + suffix for suffix in ("id", "key", "no", "code", "uuid")}:
        score += 4
    elif pcol and not generic and ccol.endswith(pcol):
        score += 2
    if ccol == ptable:
        score += 1
    if indexed:
        score += 2
    if primary:
        score += 1
    return score


def _rank_pairs(infos: list[dict]) -> list[_Pair]:
    prepared: list[tuple[info, dict[str, dict], list[tuple[str, str, bool]], set[str]]] = []
    for info in infos:
        columns = _column_map(info)
        keys, indexed = _keys_of(info)
        prepared.append((info, columns, keys, indexed))
    pairs: list[_Pair] = []
    for p_info, p_columns, keys, _ in prepared:
        schema = p_info.get("schema") or None
        p_table = str(p_info.get("table") or "")
        for p_name, family, is_primary in keys:
            p_raw = p_columns[p_name.casefold()]
            parent = _Column(schema, p_table, p_name, str(p_raw.get("type") or ""), family)
            for c_info, c_columns, _, c_indexed in prepared:
                c_schema = c_info.get("schema") or None
                c_table = str(c_info.get("table") or "")
                for c_folded, c_raw in c_columns.items():
                    c_family = _family(c_raw.get("type"))
                    if c_family != family:
                        continue
                    if c_schema == schema and c_table == p_table and c_folded == p_name.casefold():
                        continue
                    child = _Column(c_schema, c_table, str(c_raw.get("name")), str(c_raw.get("type") or ""), c_family)
                    indexed = c_folded in c_indexed
                    score = _name_score(parent, child, indexed, is_primary)
                    pairs.append(_Pair(parent, child, score, indexed, is_primary))
    pairs.sort(
        key=lambda pair: (
            -pair.score,
            (pair.parent.schema or "").casefold(),
            pair.parent.table.casefold(),
            pair.parent.column.casefold(),
            (pair.child.schema or "").casefold(),
            pair.child.table.casefold(),
            pair.child.column.casefold(),
        )
    )
    return pairs


def _value_key(value):
    """Exact comparable identity. No trimming, folding, or numeric coercion."""
    if value is None:
        return None
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return ("float", value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return ("decimal", value)
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, (datetime, date, day_time)):
        return (type(value).__name__, value)
    if isinstance(value, UUID):
        return ("uuid", value)
    return None


def _sqlite_storage(value) -> str | None:
    if isinstance(value, bool) or isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "real"
    if isinstance(value, str):
        return "text"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "blob"
    return None


class _Profiler:
    def __init__(self, profile: dict, connection, settings: dict, *, cancelled=None):
        self.profile = profile
        self.kind = str(profile.get("kind") or "")
        self.connection = connection
        self.settings = settings
        self.cancelled = cancelled or (lambda: False)
        self.budget_ms = int(settings["budgetMs"])
        self.started = time.monotonic()
        self.deadline = self.started + self.budget_ms / 1000.0
        self.queries = 0
        self.samples: dict[tuple, dict] = {}
        self._sqlite_timeout_armed = False

    def elapsed_ms(self) -> int:
        return max(0, int(round((time.monotonic() - self.started) * 1000)))

    def remaining_ms(self) -> int:
        return max(0, int((self.deadline - time.monotonic()) * 1000))

    def check_live(self) -> None:
        if self.cancelled():
            raise _Inconclusive("cancelled")
        if self.remaining_ms() <= 0:
            raise _Inconclusive("budget_exhausted")

    def _classify(self, error: Exception) -> str:
        if engines._is_timeout(error):
            return "timeout"
        text = engines._prose_of(error)
        if "permission" in text or "privilege" in text or "not authorized" in text or "prohibited" in text:
            return "permission_denied"
        if isinstance(error, (TimeoutError,)):
            return "timeout"
        return "query_error"

    def _run(self, sql: str, params: list | tuple = (), *, fetch: int | None = None) -> list:
        self.check_live()
        slice_ms = max(1, min(self.remaining_ms(), self.budget_ms))
        engines.set_statement_timeout(self.profile, self.connection, slice_ms)
        if self.kind == "sqlite":
            self._sqlite_timeout_armed = True
        cursor = None
        self.queries += 1
        try:
            cursor = self.connection.cursor()
            cursor.execute(sql, params)
            if fetch is None:
                return []
            return list(cursor.fetchmany(fetch))
        except Exception as error:  # noqa: BLE001 - only a sanitized reason leaves here
            try:
                self.connection.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise _Inconclusive(self._classify(error)) from None
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:  # noqa: BLE001
                    pass

    def close(self) -> None:
        try:
            self.connection.rollback()
        except Exception:  # noqa: BLE001
            pass
        if self.kind == "sqlite":
            try:
                engines._disarm_sqlite_timeout(self.connection)
            except Exception:  # noqa: BLE001
                pass

    def _ident(self, column: _Column) -> str:
        return engines.qualified(self.profile, column.table, exact=True, schema=column.schema)

    def _column_sql(self, column: _Column) -> str:
        return f"{self._ident(column)}.{engines._quote_exact(self.kind, column.column)}"

    def sample(self, column: _Column) -> dict:
        key = column.endpoint()
        cached = self.samples.get(key)
        if cached is not None:
            return cached
        row_cap = int(self.settings["rowCap"])
        sql = f"SELECT {engines._quote_exact(self.kind, column.column)} FROM {self._ident(column)} WHERE {engines._quote_exact(self.kind, column.column)} IS NOT NULL LIMIT {row_cap + 1}"
        state = {
            "rows": [], "observedRows": 0, "observedDistinct": 0, "distinct": [],
            "keys": {}, "truncated": False, "error": None,
        }
        try:
            rows = self._run(sql, (), fetch=row_cap + 1)
            state["truncated"] = len(rows) > row_cap
            if state["truncated"]:
                rows = rows[:row_cap]
            state["observedRows"] = len(rows)
            for row in rows:
                value = row[0] if row else None
                identity = _value_key(value)
                if identity is not None:
                    if identity not in state["keys"]:
                        state["keys"][identity] = value
                        state["distinct"].append(value)
                else:
                    if value is not None:
                        state["error"] = state["error"] or "non_normalizable"
            state["observedDistinct"] = len(state["distinct"])
        except _Inconclusive as error:
            state["error"] = error.reason
        self.samples[key] = state
        return state

    def _probe_batch(
        self, parent: _Column, child: _Column, batch: list, child_keys: dict,
        parent_keys: set | None = None,
    ) -> tuple[set, set, str | None]:
        """Return (matched keys, probed keys, error reason)."""
        probed: set = set()
        matched: set = set()
        if self.kind == "gauss" and parent_keys is not None:
            # py_opengauss infers a bind's type from the predicate. Some
            # same-family SQL types cannot be bound across that boundary
            # (Decimal into an INTEGER predicate, date into TIMESTAMP). Under
            # strict identity their Python types can never match anyway, so
            # record those values as probed/unmatched instead of sending a
            # binding that the driver rejects.
            bindable = {identity[0] for identity in parent_keys if identity}
            compatible = []
            for value in batch:
                identity = _value_key(value)
                if identity is not None and identity[0] not in bindable:
                    probed.add(identity)
                else:
                    compatible.append(value)
            batch = compatible
            if not batch:
                return matched, probed, None
        groups: list[tuple[str | None, list]] = [(None, batch)]
        if self.kind == "sqlite":
            grouped: dict[str, list] = {}
            for value in batch:
                storage = _sqlite_storage(value)
                if storage is None:
                    continue
                grouped.setdefault(storage, []).append(value)
            if sum(len(values) for values in grouped.values()) != len(batch):
                return matched, probed, "non_normalizable"
            groups = list(grouped.items())
        for storage, values in groups:
            marks = ", ".join("?" if self.kind == "sqlite" else "%s" for _ in values)
            base = f"SELECT {engines._quote_exact(self.kind, parent.column)} FROM {self._ident(parent)} WHERE {engines._quote_exact(self.kind, parent.column)} IN ({marks})"
            args: list = list(values)
            if self.kind == "sqlite":
                base += f" AND typeof({engines._quote_exact(self.kind, parent.column)}) = ?"
                args.append(storage)
            try:
                rows = self._run(base, args, fetch=len(values) + 1)
            except _Inconclusive as error:
                return matched, probed, error.reason
            for row in rows:
                identity = _value_key(row[0] if row else None)
                if identity in child_keys:
                    matched.add(identity)
            for value in values:
                identity = _value_key(value)
                if identity is not None:
                    probed.add(identity)
        return matched, probed, None

    def depth(self, pair: _Pair) -> tuple[str, int | None, str | None]:
        """One confirmed full anti-join. Returns (grade, orphanRows, error)."""
        self.check_live()
        c_col = f"c.{engines._quote_exact(self.kind, pair.child.column)}"
        p_col = f"p.{engines._quote_exact(self.kind, pair.parent.column)}"
        condition = f"{p_col} = {c_col}"
        if self.kind == "sqlite":
            condition += f" AND typeof({p_col}) = typeof({c_col})"
        sql = (
            f"SELECT COUNT(*) FROM {self._ident(pair.child)} c "
            f"WHERE {c_col} IS NOT NULL AND NOT EXISTS ("
            f"SELECT 1 FROM {self._ident(pair.parent)} p WHERE {condition})"
        )
        try:
            rows = self._run(sql, (), fetch=1)
            if not rows:
                return "C", None, "query_error"
            orphans = max(0, int(rows[0][0] or 0))
            return ("A" if orphans == 0 else "D"), orphans, None
        except _Inconclusive as error:
            return "C", None, error.reason

    def run(self, pair: _Pair, run_id: str, source_version: str) -> dict:
        parent, child = pair.parent, pair.child
        observed = {
            "probedDistinct": 0, "matchedDistinct": 0, "unmatchedDistinct": 0,
            "parentFoundDistinct": 0, "unmatchedRows": 0, "orphanRows": 0,
        }
        flags: list[str] = []
        child_state = self.sample(child)
        parent_state = self.sample(parent)
        child_sample = child_state
        truncated = bool(child_sample.get("truncated"))
        observed_rows = int(child_sample.get("observedRows") or 0)
        observed_distinct = int(child_sample.get("observedDistinct") or 0)
        reason: str | None = None
        grade = "C"
        try:
            self.check_live()
            if child_state.get("error"):
                reason = child_state["error"]
            elif observed_rows == 0:
                reason = "empty_sample"
            else:
                low_max = int(self.settings["lowCardMax"])
                low_percent = int(self.settings["lowCardPercent"])
                if observed_distinct <= low_max or observed_distinct * 100 <= observed_rows * low_percent:
                    flags.append("commonDomain")
                probed_keys: set = set()
                matched_keys: set = set()
                batch_size = int(self.settings["batchSize"])
                distinct_values = list(child_sample["distinct"])
                parent_keys = (
                    set(parent_state.get("keys") or {})
                    if self.kind == "gauss" and not parent_state.get("error")
                    else None
                )
                for start in range(0, len(distinct_values), batch_size):
                    self.check_live()
                    batch = distinct_values[start:start + batch_size]
                    matched, probed, error = self._probe_batch(
                        parent, child, batch, child_sample["keys"], parent_keys,
                    )
                    matched_keys.update(matched)
                    probed_keys.update(probed)
                    if error:
                        reason = error
                        break
                observed["probedDistinct"] = len(probed_keys)
                observed["matchedDistinct"] = len(matched_keys)
                observed["unmatchedDistinct"] = max(0, len(probed_keys) - len(matched_keys))
                observed["parentFoundDistinct"] = len(matched_keys)
                if reason is None:
                    parent_keys = set(parent_state.get("keys") or {})
                    if parent_keys and parent_keys.issubset(set(child_sample["keys"])):
                        flags.append("directionAmbiguous")
                    reason = "sample_truncated" if truncated else "sample_only"
                    if observed["unmatchedDistinct"] > 0:
                        grade = "D"
                    elif "commonDomain" in flags or "directionAmbiguous" in flags:
                        grade = "D"
                    elif observed_rows < int(self.settings["minSample"]):
                        grade = "C"
                    else:
                        grade = "B"
        except _Inconclusive as error:
            reason = error.reason
        if reason != "sample_only" and reason != "sample_truncated":
            # Missing values found before a timeout are still real sample misses.
            grade = "D" if observed["unmatchedDistinct"] > 0 else "C"
        evidence_profile = {
            "method": "server_profile",
            "policy": "strict-v1",
            "runId": run_id,
            "profiledAt": _now_iso(),
            "sourceVersion": source_version,
            "depth": "shallow",
            "grade": grade,
            "sampling": {
                "mode": "head",
                "rowCap": int(self.settings["rowCap"]),
                "observedRows": observed_rows,
                "observedDistinct": observed_distinct,
                "truncated": truncated,
            },
            "observed": observed,
            "coverage": {
                "complete": False,
                "reason": reason or "sample_only",
                "ms": self.elapsed_ms(),
                "queries": self.queries,
            },
            "flags": flags,
        }
        return {
            "pair": pair,
            "profile": evidence_profile,
            "grade": grade,
            "truncated": truncated,
            "reason": reason or "sample_only",
            "unmatched": observed["unmatchedDistinct"],
            "flags": flags,
        }


def _ttl_iso(depth: str, settings: dict) -> str:
    delta = timedelta(days=int(settings["fullTtlDays"])) if depth == "full" else timedelta(hours=int(settings["sampleTtlHours"]))
    return _now_iso(datetime.now(timezone.utc) + delta)


def _source_version(infos: list[dict]) -> str:
    parts = []
    for info in sorted(infos, key=lambda item: (str(item.get("schema") or ""), str(item.get("table") or ""))):
        columns = sorted(
            ((str(column.get("name")), str(column.get("type") or "")) for column in info.get("columns") or []),
            key=lambda item: item[0],
        )
        indexes = []
        for index in info.get("indexes") or []:
            if engines.usable_index(index) and index.get("unique") and len(index.get("columns") or []) == 1:
                indexes.append(str((index.get("columns") or [""])[0]))
        parts.append([
            str(info.get("schema") or ""), str(info.get("table") or ""),
            sorted(columns), sorted(str(name) for name in info.get("primaryKey") or []),
            sorted(indexes),
        ])
    raw = repr(parts).encode("utf-8")
    return "cat-" + hashlib.sha256(raw).hexdigest()[:16]


def _scope_tables(profile: dict, connection, schema: str | None, tables: list[str] | None, profiler: _Profiler) -> list[dict]:
    if tables is not None and len(tables) > 100:
        raise store.StoreError("user_error", "profile_relations accepts at most 100 explicit tables", "split the scope into smaller runs")
    profiler.check_live()
    table_limit = 500
    engines.set_statement_timeout(profile, connection, max(1, min(profiler.remaining_ms(), profiler.budget_ms)))
    if profiler.kind == "sqlite":
        profiler._sqlite_timeout_armed = True
    listing = engines.list_tables(profile, connection, schema, limit=table_limit)
    listed = {
        str(item.get("name")): item for item in listing.get("tables") or []
        if str(item.get("type") or "").upper() in ("TABLE", "BASE TABLE")
    }
    if tables is None:
        owners = sorted({
            str(name) for name in listing.get("schemas") or [] if str(name)
        })
        if schema is None and len(owners) > 1:
            raise engines.DbError(
                "needs_schema",
                "profile_relations works within one schema",
                "pass schema to choose one",
                schemas=owners,
            )
        if listing.get("truncated"):
            raise store.StoreError("user_error", "the schema has more tables than the profiling limit", "pass tables=[...] to choose a bounded scope")
        names = list(listed)
    else:
        names = []
        for raw in tables:
            text = str(raw or "").strip()
            if not text:
                continue
            table, nested_schema = engines.split_qualified(text, schema)
            if nested_schema and schema and nested_schema != schema:
                raise store.StoreError("user_error", "profile_relations works within one schema", "call once per schema")
            if table not in listed:
                raise store.StoreError("user_error", f"not a table in this scope: {table}", "call list_tables to see the available tables")
            names.append(table)
    infos: list[dict] = []
    effective_schema: str | None = None
    for name in names[:100]:
        if profiler.remaining_ms() <= 0:
            raise store.StoreError("infra_error", "profiling budget ran out while reading the catalog", "retry or narrow the table scope")
        try:
            info = engines.describe_table(profile, connection, name, schema, timeout_ms=max(1, min(profiler.remaining_ms(), profiler.budget_ms)), ask=False)
        except Exception:  # noqa: BLE001 - one unreadable table cannot abort the rest
            continue
        owner = str(info.get("schema") or "") or None
        if profile.get("kind") == "sqlite":
            owner = None
        if effective_schema is None:
            effective_schema = owner
        elif owner != effective_schema:
            raise store.StoreError("user_error", "profile_relations works within one schema", "call once per schema")
        info = dict(info, schema=owner)
        infos.append(info)
    return infos


def _public_column(column: _Column) -> dict:
    result = {"table": column.table, "column": column.column}
    if column.schema:
        result["schema"] = column.schema
    return result


def _reserve_probe(entry: dict) -> str:
    probe_id = "probe_" + secrets.token_urlsafe(18)
    now = time.time()
    with _PENDING_LOCK:
        expired = [key for key, value in _PENDING.items() if value["expiresAt"] <= now]
        for key in expired:
            _PENDING.pop(key, None)
        while len(_PENDING) >= _PENDING_MAX:
            _PENDING.pop(next(iter(_PENDING)))
        entry["expiresAt"] = now + int(entry["ttlSeconds"])
        _PENDING[probe_id] = entry
    return probe_id


def _profile_selection(profile: dict, connection, *, schema: str | None = None, tables: list[str] | None = None,
                       limit: int | None = None, confirm: list[str] | None = None, cancelled=None, persist: bool = True) -> dict:
    kind = str(profile.get("kind") or "")
    if kind not in ("sqlite", "postgres", "gauss"):
        raise store.StoreError("user_error", f"profiling is not available for {kind or 'this engine'} yet", "use relation mining or manual review for this datasource")
    settings = relations.profiling_settings()
    run_id = "run_" + secrets.token_urlsafe(12)
    confirm = [str(item) for item in (confirm or []) if str(item or "").strip()]
    if len(confirm) > 100:
        raise store.StoreError("user_error", "profile_relations accepts at most 100 confirmation ids", "confirm a smaller batch")
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, (int, float)):
            raise store.StoreError("user_error", "limit must be a positive integer", "use a limit between 1 and maxPairs")
        limit = max(1, min(int(limit), int(settings["maxPairs"])))
    profiler = _Profiler(profile, connection, settings, cancelled=cancelled)
    try:
        if confirm:
            depth_requested = True
            if len(set(confirm)) != len(confirm):
                raise store.StoreError("user_error", "that confirmation plan was already used", "run profile_relations again for a fresh plan")
            identity = relations._source_key(profile)
            now = time.time()
            with _PENDING_LOCK:
                selected_entries = []
                for probe_id in confirm:
                    entry = _PENDING.get(probe_id)
                    if entry is None or entry["expiresAt"] <= now:
                        raise store.StoreError("user_error", "that confirmation plan is expired or already used", "run profile_relations again for a fresh plan")
                    if entry.get("sourceKey") != identity:
                        raise store.StoreError("user_error", "that confirmation plan belongs to another datasource", "run profile_relations again on this datasource")
                    selected_entries.append(entry)
            # Resolve fresh metadata for each planned table before consuming any plan.
            infos = []
            described: dict[tuple, dict] = {}
            for entry in selected_entries:
                tables_in_entry = []
                for side in ("child", "parent"):
                    col = entry[side]
                    marker = (col["schema"], col["table"])
                    if marker in tables_in_entry:
                        continue
                    tables_in_entry.append(marker)
                    if marker in described:
                        continue
                    try:
                        info = engines.describe_table(profile, connection, col["table"], col["schema"], timeout_ms=max(1, min(profiler.remaining_ms(), profiler.budget_ms)), ask=False)
                    except Exception:  # noqa: BLE001
                        raise store.StoreError("user_error", "the catalog changed after that plan was made", "run profile_relations again before confirming") from None
                    owner = None if kind == "sqlite" else (str(info.get("schema") or "") or None)
                    info = dict(info, schema=owner)
                    described[marker] = info
                    infos.append(info)
                if entry.get("confirmVersion") != _source_version([described[marker] for marker in tables_in_entry]):
                    raise store.StoreError("user_error", "the catalog changed after that plan was made", "run profile_relations again before confirming")
            claimed = [entry for entry in selected_entries]
            source_version = claimed[0].get("sourceVersion", "") if claimed else ""
            with _PENDING_LOCK:
                for probe_id, entry in zip(confirm, selected_entries):
                    if _PENDING.get(probe_id) is not entry:
                        raise store.StoreError("user_error", "that confirmation plan was already used", "run profile_relations again for a fresh plan")
                for probe_id in confirm:
                    _PENDING.pop(probe_id, None)
        else:
            depth_requested = False
            infos = _scope_tables(profile, connection, schema, tables, profiler)
            source_version = _source_version(infos)
            claimed = []
        if not infos and not confirm:
            return {
                "runId": run_id, "method": "server_profile", "policy": "strict-v1", "depth": "shallow",
                "elapsedMs": profiler.elapsed_ms(), "budgetMs": profiler.budget_ms,
                "testedPairs": 0, "untestedPairs": 0, "candidates": [], "needsConfirm": [],
                "sourceVersion": source_version, "inconclusive": "no_tables",
            }
        if depth_requested:
            return _run_confirmed(profile, profiler, claimed, run_id, source_version, settings, infos, persist)
        return _run_shallow(profile, profiler, infos, run_id, source_version, settings, tables is None, schema, limit, persist)
    finally:
        profiler.close()


def _record_and_present(profile: dict, results: list[dict], source_version: str, persist: bool = True) -> list[dict]:
    if not results:
        return []
    findings: list[dict] = []
    presented: list[dict] = []
    for item in results:
        pair: _Pair = item["pair"]
        evidence = item["profile"]
        if evidence.get("depth") == "full":
            evidence = dict(evidence, expiresAt=_ttl_iso("full", relations.profiling_settings()))
        else:
            evidence = dict(evidence, expiresAt=_ttl_iso("shallow", relations.profiling_settings()))
        item["profile"] = evidence
        if persist:
            findings.append({
                "schema": pair.child.schema, "table": pair.child.table, "column": pair.child.column,
                "refSchema": pair.parent.schema, "refTable": pair.parent.table, "refColumn": pair.parent.column,
                "profile": evidence, "indexed": pair.indexed,
            })
        else:
            presented.append({
                "edgeId": relations.edge_id(pair.child.endpoint_dict(), pair.parent.endpoint_dict()),
                "from": pair.child.endpoint_dict(), "to": pair.parent.endpoint_dict(),
                "grade": evidence["grade"], "status": "not_saved", "source": "profiled",
                "profile": evidence, "needsConfirmation": bool(item.get("needsConfirmation")),
            })
    if not persist:
        return presented
    outcome = relations.record_profile(profile, findings)
    for item, recorded in zip(results, outcome["items"]):
        edge = recorded.get("edge")
        if edge is None and recorded.get("rejected"):
            wanted = relations.edge_id(item["pair"].child.endpoint_dict(), item["pair"].parent.endpoint_dict())
            edge = next((saved for saved in relations.load(profile)["edges"] if saved.get("id") == wanted), None)
        if edge is None:
            presented.append(None)
            continue
        pair = item["pair"]
        presented.append({
            "edgeId": edge.get("id"),
            "from": pair.child.endpoint_dict(),
            "to": pair.parent.endpoint_dict(),
            "grade": item["profile"]["grade"],
            "status": edge.get("status"),
            "source": edge.get("source"),
            "profile": item["profile"],
            "needsConfirmation": bool(item.get("needsConfirmation")) and edge.get("status") != "rejected",
        })
    return presented


def _column_from_dict(data: dict) -> _Column:
    return _Column(data.get("schema"), str(data.get("table") or ""), str(data.get("column") or ""), str(data.get("type") or ""), str(data.get("family") or ""))


def _run_shallow(profile: dict, profiler: _Profiler, infos: list[dict], run_id: str, source_version: str,
                 settings: dict, whole_schema: bool, schema: str | None, limit: int | None = None, persist: bool = True) -> dict:
    pairs = _rank_pairs(infos)
    cap = min(int(settings["maxPairs"]), limit) if limit is not None else int(settings["maxPairs"])
    selected = pairs[:cap]
    results: list[dict] = []
    untested = 0
    seen_edges: set[str] = set()
    for pair in selected:
        eid = relations.edge_id(pair.child.endpoint_dict(), pair.parent.endpoint_dict())
        if eid in seen_edges:
            untested += 1
            continue
        seen_edges.add(eid)
        if profiler.remaining_ms() <= 0 or profiler.cancelled():
            untested += 1
            continue
        before = profiler.elapsed_ms()
        item = profiler.run(pair, run_id, source_version)
        item["elapsedMs"] = max(0, profiler.elapsed_ms() - before)
        item["needsConfirmation"] = _offers_depth(item, settings)
        results.append(item)
    base_evidence = {
        "sourceKey": relations._source_key(profile),
        "sourceVersion": source_version,
        "ttlSeconds": settings["confirmTtlSeconds"],
        "runId": run_id,
    }
    presented = _record_and_present(profile, results, source_version, persist)
    needs_confirm: list[dict] = []
    for item, shown in zip(results, presented):
        if shown is None or shown.get("status") == "rejected" or not item.get("needsConfirmation"):
            continue
        pair: _Pair = item["pair"]
        parent_info = next((
            info for info in infos
            if str(info.get("table")) == pair.parent.table
            and (str(info.get("schema") or "") or None) == pair.parent.schema
        ), None)
        entry = dict(base_evidence)
        involved = []
        for side_table, side_schema in dict.fromkeys([
            (pair.parent.table, pair.parent.schema), (pair.child.table, pair.child.schema),
        ]):
            side_info = next((
                info for info in infos
                if str(info.get("table")) == side_table and (str(info.get("schema") or "") or None) == side_schema
            ), None)
            if side_info is not None:
                involved.append(side_info)
        entry["confirmVersion"] = _source_version(involved)
        entry.update({
            "pair": {"from": pair.child.endpoint_dict(), "to": pair.parent.endpoint_dict()},
            "child": {"schema": pair.child.schema, "table": pair.child.table, "column": pair.child.column, "type": pair.child.type_name, "family": pair.child.family},
            "parent": {"schema": pair.parent.schema, "table": pair.parent.table, "column": pair.parent.column, "type": pair.parent.type_name, "family": pair.parent.family},
        })
        probe_id = _reserve_probe(entry)
        needs_confirm.append({
            "probeId": probe_id,
            "edgeId": shown["edgeId"],
            "pair": entry["pair"],
            "estimatedRows": (parent_info or {}).get("rowEstimate"),
            "reason": "sample_truncated" if item.get("truncated") else "sample_only",
            "expiresInSeconds": settings["confirmTtlSeconds"],
        })
    return {
        "runId": run_id,
        "method": "server_profile",
        "policy": "strict-v1",
        "depth": "shallow",
        "elapsedMs": profiler.elapsed_ms(),
        "budgetMs": profiler.budget_ms,
        "testedPairs": len(results),
        "untestedPairs": untested + max(0, len(pairs) - len(selected)),
        "candidates": [item for item in presented if item is not None],
        "needsConfirm": needs_confirm,
        "sourceVersion": source_version,
        "truncatedScope": len(pairs) > len(selected) or (whole_schema and len(infos) >= 100),
    }


def _offers_depth(item: dict, settings: dict) -> bool:
    profile = item["profile"]
    reason = profile["coverage"]["reason"]
    if reason not in ("sample_only", "sample_truncated"):
        return False
    if item["grade"] not in ("B", "C"):
        return False
    if item["unmatched"] > 0 or item["flags"]:
        return False
    return profile["sampling"]["observedRows"] >= int(settings["minSample"])


def _run_confirmed(profile: dict, profiler: _Profiler, claimed: list[dict], run_id: str,
                   source_version: str, settings: dict, infos: list[dict], persist: bool = True) -> dict:
    results: list[dict] = []
    skipped = 0
    for entry in claimed:
        parent = _column_from_dict(entry["parent"])
        child = _column_from_dict(entry["child"])
        pair = _Pair(parent, child, 0, False, False)
        if profiler.remaining_ms() <= 0 or profiler.cancelled():
            skipped += 1
            continue
        grade, orphans, error = profiler.depth(pair)
        if error is not None or orphans is None:
            reason = error or "query_error"
            complete = False
            orphan_rows = 0
        else:
            complete = True
            orphan_rows = orphans
            reason = "complete"
        observed = {
            "probedDistinct": 0, "matchedDistinct": 0, "unmatchedDistinct": 0,
            "parentFoundDistinct": 0, "unmatchedRows": 0, "orphanRows": orphan_rows,
        }
        evidence_profile = {
            "method": "server_profile", "policy": "strict-v1", "runId": run_id,
            "profiledAt": _now_iso(), "sourceVersion": source_version, "depth": "full",
            "grade": grade if complete else "C",
            "sampling": {"mode": "head", "rowCap": int(settings["rowCap"]), "observedRows": 0, "observedDistinct": 0, "truncated": False},
            "observed": observed,
            "coverage": {"complete": complete, "reason": reason, "ms": profiler.elapsed_ms(), "queries": profiler.queries},
            "flags": [],
        }
        results.append({
            "pair": pair, "profile": evidence_profile, "grade": evidence_profile["grade"],
            "truncated": False, "reason": reason, "unmatched": 0,
            "flags": [], "needsConfirmation": False,
        })
    presented = _record_and_present(profile, results, source_version, persist)
    return {
        "runId": run_id, "method": "server_profile", "policy": "strict-v1", "depth": "full",
        "elapsedMs": profiler.elapsed_ms(), "budgetMs": profiler.budget_ms,
        "testedPairs": len(results), "untestedPairs": skipped,
        "candidates": [item for item in presented if item is not None], "needsConfirm": [], "sourceVersion": source_version,
    }


def profile_relations(profile: dict, connection, *, schema: str | None = None, tables: list[str] | None = None,
                      limit: int | None = None, confirm: list[str] | None = None, cancelled=None, persist: bool = True) -> dict:
    """Entry point used by MCP and the read-only CLI. Never changes trust."""
    return _profile_selection(
        profile, connection, schema=schema, tables=tables, limit=limit, confirm=confirm,
        cancelled=cancelled, persist=persist,
    )


def clear_pending() -> None:
    """Test helper: forget short-lived confirmation plans."""
    with _PENDING_LOCK:
        _PENDING.clear()
