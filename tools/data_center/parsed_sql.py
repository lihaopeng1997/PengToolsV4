"""Single-parse SQL AST plan for Data Center read-only policy and rewriting.

Consolidates redundant ``sqlglot.parse`` passes across ``SQLPolicy``,
``TargetSQLPolicy``, ``QueryExecutor``, and ``ReadOnlyDriverAdapter`` behind a
bounded LRU cache, adds recursive ``exp.Union`` read-only support, unifies
``COUNT(*)`` / ``COUNT(1)`` detection, and safely qualifies bare table names
when bound to a single target schema.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
import threading
from typing import Any

import sqlglot
from sqlglot import ErrorLevel, exp
from sqlglot.dialects import mysql as _sqlglot_mysql, oracle as _sqlglot_oracle  # noqa: F401
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope


_MAX_CACHE_ENTRIES = 128
_CACHE_LOCK = threading.Lock()
_PLAN_CACHE: OrderedDict[tuple[str, str], "ParsedSqlPlan"] = OrderedDict()


@dataclass(frozen=True, slots=True)
class TableReference:
    """One physical table reference discovered via ``traverse_scope``."""

    name: str
    schema: str
    catalog: str
    schema_quoted: bool = False
    catalog_quoted: bool = False


@dataclass(frozen=True, slots=True)
class ParsedSqlPlan:
    """Immutable, single-parse summary of one SQL statement."""

    ok: bool
    sql: str
    dialect: str
    statement: Any = None
    statement_count: int = 0
    root_type: str = ""
    is_readonly_query_root: bool = False
    tables: tuple[str, ...] = ()
    physical_tables: tuple[TableReference, ...] = ()
    is_scalar_count: bool = False
    count_kind: str | None = None
    error_code: str = ""


def _is_readonly_query_root(node: Any) -> bool:
    """Allow top-level SELECT or recursive UNION/UNION ALL of SELECT branches."""
    if isinstance(node, exp.Select):
        return True
    if isinstance(node, exp.Union):
        left = getattr(node, "this", None)
        right = getattr(node, "expression", None)
        return _is_readonly_query_root(left) and _is_readonly_query_root(right)
    if isinstance(node, exp.Subquery):
        return _is_readonly_query_root(getattr(node, "this", None))
    return False


def _collect_table_names(statement: Any) -> tuple[str, ...]:
    names: list[str] = []
    for table in statement.find_all(exp.Table):
        name = str(table.name).strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _collect_physical_tables(statement: Any) -> tuple[TableReference, ...]:
    refs: list[TableReference] = []
    try:
        scopes = traverse_scope(statement)
    except Exception:
        scopes = ()
    if scopes:
        for scope in scopes:
            for source in scope.sources.values():
                if isinstance(source, exp.Table):
                    refs.append(
                        TableReference(
                            name=str(source.name or "").strip(),
                            schema=str(source.db or "").strip(),
                            catalog=str(source.catalog or "").strip(),
                            schema_quoted=bool(getattr(source.args.get("db"), "args", {}).get("quoted", False)),
                            catalog_quoted=bool(getattr(source.args.get("catalog"), "args", {}).get("quoted", False)),
                        )
                    )
    else:
        cte_names = {
            str(cte.alias_or_name or "").strip().casefold()
            for cte in statement.find_all(exp.CTE)
            if str(cte.alias_or_name or "").strip()
        }
        for table in statement.find_all(exp.Table):
            tname = str(table.name or "").strip()
            sname = str(table.db or "").strip()
            if not sname and tname.casefold() in cte_names:
                continue
            refs.append(
                TableReference(
                    name=tname,
                    schema=sname,
                    catalog=str(table.catalog or "").strip(),
                    schema_quoted=bool(getattr(table.args.get("db"), "args", {}).get("quoted", False)),
                    catalog_quoted=bool(getattr(table.args.get("catalog"), "args", {}).get("quoted", False)),
                )
            )
    return tuple(refs)


def _detect_scalar_count(statement: Any) -> tuple[bool, str | None]:
    """Identify single-row ``SELECT COUNT(*)`` / ``SELECT COUNT(1)`` / ``COUNT(col)``."""
    if not isinstance(statement, exp.Select):
        return False, None
    if statement.args.get("group") is not None or statement.args.get("having") is not None:
        return False, None
    projections = list(statement.expressions or ())
    if len(projections) != 1:
        return False, None
    expr = projections[0]
    if isinstance(expr, exp.Alias):
        expr = expr.this
    if not isinstance(expr, exp.Count):
        return False, None
    arg = expr.this
    if isinstance(arg, exp.Star):
        return True, "rows"
    if isinstance(arg, exp.Literal) and not arg.is_string and str(arg.this).strip() in {"1", "0"}:
        return True, "rows"
    return True, "aggregate"


def parse_sql_plan(sql: str, dialect: str) -> ParsedSqlPlan:
    """Parse ``sql`` once for ``dialect`` and cache the immutable plan."""
    clean_sql = str(sql or "").strip()
    clean_dialect = str(dialect or "oracle").strip().lower()
    cache_key = (clean_dialect, clean_sql)
    with _CACHE_LOCK:
        cached = _PLAN_CACHE.get(cache_key)
        if cached is not None:
            _PLAN_CACHE.move_to_end(cache_key)
            return cached

    try:
        statements = sqlglot.parse(clean_sql, read=clean_dialect, error_level=ErrorLevel.RAISE)
    except ImportError:
        return ParsedSqlPlan(
            ok=False,
            sql=clean_sql,
            dialect=clean_dialect,
            error_code="CAPABILITY_UNAVAILABLE",
        )
    except (SqlglotError, ValueError, TypeError):
        return ParsedSqlPlan(
            ok=False,
            sql=clean_sql,
            dialect=clean_dialect,
            error_code="SQL_INVALID",
        )

    non_empty = [stmt for stmt in statements if stmt is not None]
    if len(non_empty) != 1:
        return ParsedSqlPlan(
            ok=False,
            sql=clean_sql,
            dialect=clean_dialect,
            statement_count=len(non_empty),
            error_code="MULTI_STATEMENT",
        )

    stmt = non_empty[0]
    tables = _collect_table_names(stmt)
    physical = _collect_physical_tables(stmt)
    is_count, count_kind = _detect_scalar_count(stmt)
    plan = ParsedSqlPlan(
        ok=True,
        sql=clean_sql,
        dialect=clean_dialect,
        statement=stmt,
        statement_count=1,
        root_type=type(stmt).__name__,
        is_readonly_query_root=_is_readonly_query_root(stmt),
        tables=tables,
        physical_tables=physical,
        is_scalar_count=is_count,
        count_kind=count_kind,
    )
    with _CACHE_LOCK:
        _PLAN_CACHE[cache_key] = plan
        _PLAN_CACHE.move_to_end(cache_key)
        while len(_PLAN_CACHE) > _MAX_CACHE_ENTRIES:
            _PLAN_CACHE.popitem(last=False)
    return plan


_ORACLE_SYSTEM_CATALOG_TABLES = frozenset({
    "all_tables", "user_tables", "dba_tables",
    "all_objects", "user_objects", "dba_objects",
    "all_tab_columns", "user_tab_columns", "dba_tab_columns",
    "all_tab_comments", "user_tab_comments", "dba_tab_comments",
    "all_col_comments", "user_col_comments", "dba_col_comments",
    "all_views", "user_views", "dba_views",
    "all_constraints", "user_constraints", "dba_constraints",
    "all_cons_columns", "user_cons_columns", "dba_cons_columns",
    "all_indexes", "user_indexes", "dba_indexes",
    "all_ind_columns", "user_ind_columns", "dba_ind_columns",
    "all_synonyms", "user_synonyms", "dba_synonyms",
    "all_sequences", "user_sequences", "dba_sequences",
    "all_source", "user_source", "dba_source",
    "tab", "cat", "dict", "dictionary",
})


def is_system_catalog_table(name: str, schema: str = "", provider: str = "") -> bool:
    """Detect Oracle/MySQL system dictionary tables that belong to metadata tools."""
    t = str(name or "").strip().strip('"`[]').casefold()
    s = str(schema or "").strip().strip('"`[]').casefold()
    prov = str(provider or "").strip().casefold()
    if s in {"information_schema", "performance_schema", "sys", "oceanbase"}:
        return True
    if prov in {"oracle", "oceanbase_oracle", "dameng"}:
        if t in _ORACLE_SYSTEM_CATALOG_TABLES or t.startswith(("v$", "gv$", "dba_", "cdb_")):
            return True
    return False


def qualify_bare_tables(
    sql: str,
    *,
    dialect: str,
    default_schema: str,
    provider: str = "",
) -> str:
    """Safely qualify bare physical tables when bound to a single target schema.

    Skips CTE aliases, already-qualified tables, system catalog views, and
    Oracle's built-in ``DUAL``.  Returns the original SQL unchanged when no
    bare physical tables exist or if parsing fails.
    """
    schema_clean = str(default_schema or "").strip().strip('"`[]')
    if not schema_clean:
        return str(sql or "")
    plan = parse_sql_plan(sql, dialect)
    if not plan.ok or plan.statement is None or not plan.is_readonly_query_root:
        return str(sql or "")
    prov = str(provider or "").strip().casefold()
    needs_rewrite = any(
        not ref.schema
        and not (ref.name.casefold() == "dual" and prov in {"oracle", "oceanbase_oracle", "dameng"})
        and not is_system_catalog_table(ref.name, "", prov)
        for ref in plan.physical_tables
    )
    if not needs_rewrite:
        return plan.sql

    cloned = plan.statement.copy()
    changed = False
    try:
        scopes = traverse_scope(cloned)
    except Exception:
        return plan.sql
    for scope in scopes:
        for source in scope.sources.values():
            if not isinstance(source, exp.Table):
                continue
            if str(source.db or "").strip():
                continue
            tname = str(source.name or "").strip()
            if not tname or "@" in tname:
                continue
            if tname.casefold() == "dual" and prov in {"oracle", "oceanbase_oracle", "dameng"}:
                continue
            if is_system_catalog_table(tname, "", prov):
                continue
            source.set("db", exp.to_identifier(schema_clean))
            changed = True
    if not changed:
        return plan.sql
    try:
        return cloned.sql(dialect=plan.dialect)
    except Exception:
        return plan.sql


def clear_sql_plan_cache() -> None:
    with _CACHE_LOCK:
        _PLAN_CACHE.clear()


__all__ = [
    "ParsedSqlPlan",
    "TableReference",
    "clear_sql_plan_cache",
    "is_system_catalog_table",
    "parse_sql_plan",
    "qualify_bare_tables",
]
