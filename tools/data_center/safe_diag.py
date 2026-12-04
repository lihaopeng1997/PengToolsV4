"""Safe database error diagnostic extractor for self-repairing read-only SQL.

Strips connection strings, IP addresses, ports, credentials, and quoted data
literals while preserving structured database error codes (ORA-xxxxx / MySQL
numeric codes), diagnostic categories, and schema-safe object/column symbols so
the model can correct broken SQL without receiving sensitive host details.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re


_ORA_CODE_RE = re.compile(r"\b(ORA-\d{4,5})\b", re.I)
_MYSQL_CODE_RE = re.compile(r"(?:\bError\s+|\(|\b)(\d{4})(?:\s*\)|:|\s*,)", re.I)
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#.]{0,127}$")

_ORA_00904_COL_RE = re.compile(r'ORA-00904[^"\']*["\']([A-Za-z0-9_$#.]{1,128})["\']', re.I)
_MYSQL_UNKNOWN_COL_RE = re.compile(r"Unknown\s+column\s+['`\"]([A-Za-z0-9_$#.]{1,128})['`\"]", re.I)
_MYSQL_NO_TABLE_RE = re.compile(r"Table\s+['`\"]([A-Za-z0-9_$#.]{1,128})['`\"]\s+doesn't\s+exist", re.I)
_AMBIGUOUS_COL_RE = re.compile(r"Column\s+['`\"]([A-Za-z0-9_$#.]{1,128})['`\"]\s+.*ambiguous", re.I)
_UNKNOWN_FUNC_RE = re.compile(r"(?:FUNCTION|procedure)\s+['`\"]?([A-Za-z0-9_$#.]{1,128})['`\"]?\s+does\s+not\s+exist", re.I)


@dataclass(frozen=True, slots=True)
class SafeDbDiagnostic:
    """Host-safe diagnostic summary safe to include in model tool results."""

    category: str
    db_code: str = ""
    symbol: str = ""
    message: str = ""

    def format_for_model(self) -> str:
        if self.message:
            return self.message
        head = f"{self.category}({self.symbol})" if self.symbol else self.category
        return f"{head} [{self.db_code}]" if self.db_code else head


def _sanitize_symbol(raw: str, *, allowed_schemas: Sequence[str] = ()) -> str:
    cleaned = str(raw or "").strip().strip('"`\'[]')
    if not cleaned or not _SAFE_IDENT_RE.match(cleaned):
        return ""
    if "." in cleaned and allowed_schemas:
        allowed_fold = {str(s or "").strip().casefold() for s in allowed_schemas if str(s or "").strip()}
        parts = cleaned.split(".")
        # If first part looks like a schema not in allowlist, keep only the final column/table token.
        if len(parts) >= 2 and parts[0].casefold() not in allowed_fold:
            tail = parts[-1]
            return tail if _SAFE_IDENT_RE.match(tail) else ""
    return cleaned


class SafeDbDiagnosticExtractor:
    """Extract safe, actionable SQL error hints from raw DB-API exceptions."""

    @classmethod
    def extract(
        cls,
        error: BaseException | str,
        *,
        allowed_schemas: Sequence[str] = (),
    ) -> SafeDbDiagnostic | None:
        raw_text = str(error or "").strip()
        if not raw_text:
            return None

        ora_match = _ORA_CODE_RE.search(raw_text)
        ora_code = ora_match.group(1).upper() if ora_match else ""
        mysql_code = ""
        if not ora_code:
            for candidate in _MYSQL_CODE_RE.findall(raw_text):
                if candidate in {"1054", "1146", "1064", "1052", "1142", "1305", "1109", "1292", "1366", "3024"}:
                    mysql_code = candidate
                    break
        # Check DB-API integer args tuple (e.g. PyMySQL OperationalError(1054, "..."))
        if not ora_code and not mysql_code and isinstance(error, BaseException) and error.args:
            first = error.args[0]
            if isinstance(first, int) and str(first) in {"1054", "1146", "1064", "1052", "1142", "1305", "1109", "1292", "1366", "3024"}:
                mysql_code = str(first)

        # 1) Column not found: ORA-00904 / MySQL 1054
        if ora_code == "ORA-00904" or mysql_code == "1054" or "invalid identifier" in raw_text.lower() or "unknown column" in raw_text.lower():
            m = _ORA_00904_COL_RE.search(raw_text) or _MYSQL_UNKNOWN_COL_RE.search(raw_text)
            sym = _sanitize_symbol(m.group(1) if m else "", allowed_schemas=allowed_schemas)
            code_tag = ora_code or (f"MYSQL-{mysql_code}" if mysql_code else "SQL-COL")
            label = f"COLUMN_NOT_FOUND({sym})" if sym else "COLUMN_NOT_FOUND"
            return SafeDbDiagnostic(
                category="COLUMN_NOT_FOUND",
                db_code=code_tag,
                symbol=sym,
                message=f"{label} [{code_tag}]：字段不存在或标识符拼写有误，请先通过 describe_object 核对真实列名。",
            )

        # 2) Table/view not found: ORA-00942 / MySQL 1146
        if ora_code == "ORA-00942" or mysql_code == "1146" or "table or view does not exist" in raw_text.lower():
            m = _MYSQL_NO_TABLE_RE.search(raw_text)
            sym = _sanitize_symbol(m.group(1) if m else "", allowed_schemas=allowed_schemas)
            code_tag = ora_code or (f"MYSQL-{mysql_code}" if mysql_code else "SQL-TBL")
            label = f"TABLE_NOT_FOUND({sym})" if sym else "TABLE_NOT_FOUND"
            return SafeDbDiagnostic(
                category="TABLE_NOT_FOUND",
                db_code=code_tag,
                symbol=sym,
                message=f"{label} [{code_tag}]：表或视图不存在或缺少 schema 限定，请通过 search_objects 核对对象名。",
            )

        # 3) Ambiguous column: ORA-00918 / MySQL 1052
        if ora_code == "ORA-00918" or mysql_code == "1052" or "column ambiguously defined" in raw_text.lower():
            m = _AMBIGUOUS_COL_RE.search(raw_text)
            sym = _sanitize_symbol(m.group(1) if m else "", allowed_schemas=allowed_schemas)
            code_tag = ora_code or (f"MYSQL-{mysql_code}" if mysql_code else "SQL-AMB")
            label = f"AMBIGUOUS_COLUMN({sym})" if sym else "AMBIGUOUS_COLUMN"
            return SafeDbDiagnostic(
                category="AMBIGUOUS_COLUMN",
                db_code=code_tag,
                symbol=sym,
                message=f"{label} [{code_tag}]：多表关联中存在同名列，请为列加上明确表别名。",
            )

        # 4) Syntax error: ORA-00933 / ORA-00907 / ORA-00936 / ORA-00923 / MySQL 1064
        if ora_code in {"ORA-00933", "ORA-00907", "ORA-00936", "ORA-00923", "ORA-00900"} or mysql_code == "1064":
            code_tag = ora_code or f"MYSQL-{mysql_code}"
            return SafeDbDiagnostic(
                category="SQL_SYNTAX_ERROR",
                db_code=code_tag,
                message=f"SQL_SYNTAX_ERROR [{code_tag}]：SQL 语法与当前数据库方言不匹配，请检查分页、日期函数与括号。",
            )

        # 5) Type / date format mismatch: ORA-01722 / ORA-01861 / ORA-01843 / MySQL 1292
        if ora_code in {"ORA-01722", "ORA-01861", "ORA-01843", "ORA-01858", "ORA-00932"} or mysql_code in {"1292", "1366"}:
            code_tag = ora_code or f"MYSQL-{mysql_code}"
            return SafeDbDiagnostic(
                category="TYPE_MISMATCH",
                db_code=code_tag,
                message=f"TYPE_MISMATCH [{code_tag}]：字段类型或日期格式不匹配，请使用 TO_DATE 或 CAST 等显式类型转换。",
            )

        # 6) Missing function: MySQL 1305
        if mysql_code == "1305":
            m = _UNKNOWN_FUNC_RE.search(raw_text)
            sym = _sanitize_symbol(m.group(1) if m else "", allowed_schemas=allowed_schemas)
            label = f"FUNCTION_NOT_FOUND({sym})" if sym else "FUNCTION_NOT_FOUND"
            return SafeDbDiagnostic(
                category="FUNCTION_NOT_FOUND",
                db_code="MYSQL-1305",
                symbol=sym,
                message=f"{label} [MYSQL-1305]：函数在当前方言中不存在，请改用对应数据库内置只读函数。",
            )

        # 7) Permission denied: ORA-01031 / MySQL 1142
        if ora_code == "ORA-01031" or mysql_code == "1142":
            code_tag = ora_code or f"MYSQL-{mysql_code}"
            return SafeDbDiagnostic(
                category="PERMISSION_DENIED",
                db_code=code_tag,
                message=f"PERMISSION_DENIED [{code_tag}]：当前只读账号对该对象无查询权限。",
            )

        # 8) Query timeout: ORA-01013 / MySQL 3024
        if ora_code == "ORA-01013" or mysql_code == "3024":
            code_tag = ora_code or f"MYSQL-{mysql_code}"
            return SafeDbDiagnostic(
                category="QUERY_TIMEOUT",
                db_code=code_tag,
                message=f"QUERY_TIMEOUT [{code_tag}]：查询被数据库超时中止，请缩小筛选范围或加上索引条件。",
            )

        # 9) Generic ORA code (safe code only, zero raw text)
        if ora_code:
            return SafeDbDiagnostic(
                category="DB_QUERY_ERROR",
                db_code=ora_code,
                message=f"DB_QUERY_ERROR [{ora_code}]：只读查询执行失败，请检查表名、列名与方言写法。",
            )
        return None

    @classmethod
    def from_sql_policy_evidence(cls, evidence: Sequence[str]) -> SafeDbDiagnostic | None:
        """Extract safe rejected-function hints from ``SQLDecision.evidence``."""
        for item in evidence or ():
            text = str(item or "")
            if text.startswith("function=UNKNOWN:"):
                fn = _sanitize_symbol(text.split("function=UNKNOWN:", 1)[1])
                label = f"FUNCTION_DENIED({fn})" if fn else "FUNCTION_DENIED"
                return SafeDbDiagnostic(
                    category="FUNCTION_DENIED",
                    symbol=fn,
                    message=f"{label}：函数未在只读安全白名单中，请改用标准只读 SQL 表达式。",
                )
            if text.startswith("function="):
                fn = _sanitize_symbol(text.split("function=", 1)[1])
                label = f"FUNCTION_DENIED({fn})" if fn else "FUNCTION_DENIED"
                return SafeDbDiagnostic(
                    category="FUNCTION_DENIED",
                    symbol=fn,
                    message=f"{label}：禁止调用包含副作用或阻塞风险的函数或系统包。",
                )
        return None


__all__ = ["SafeDbDiagnostic", "SafeDbDiagnosticExtractor"]
