"""Statement boundaries and code masks for the manual relational workbench.

Offsets are Python string indexes. This lexer does not parse procedural blocks
or assume MySQL NO_BACKSLASH_ESCAPES; ambiguous input is rejected explicitly.
"""

from dataclasses import dataclass
import re


class SqlScriptError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class SqlSegment:
    sql: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class SqlScript:
    segments: tuple[SqlSegment, ...]
    code: str


def scan_sql(sql: str, dialect: str = "generic") -> SqlScript:
    text = str(sql or "")
    mysql = dialect in {"generic", "mysql", "oceanbase_mysql"}
    oracle = dialect in {"generic", "oracle", "oceanbase_oracle"}
    mask = list(text)
    segments = []
    start = 0
    index = 0
    count = len(text)

    def blank(begin, end):
        for position in range(begin, end):
            if text[position] not in "\r\n":
                mask[position] = " "

    def append(end):
        if "".join(mask[start:end]).strip():
            segments.append(SqlSegment(text[start:end].strip(), start, end))

    while index < count:
        char = text[index]
        if text.startswith("--", index) or (mysql and char == "#"):
            # MySQL -- comments require whitespace/control after the dashes.
            if char == "-" and dialect in {"mysql", "oceanbase_mysql"} and index + 2 < count and not text[index + 2].isspace():
                index += 2
                continue
            end = index + 1
            while end < count and text[end] not in "\r\n":
                end += 1
            blank(index, end)
            index = end
            continue
        if text.startswith("/*", index):
            if mysql and (text.startswith("/*!", index) or text[index:index + 4].upper() == "/*M!"):
                raise SqlScriptError("SQL_EXECUTABLE_COMMENT_UNSUPPORTED")
            end = text.find("*/", index + 2)
            if end < 0:
                raise SqlScriptError("SQL_INCOMPLETE_COMMENT")
            blank(index, end + 2)
            index = end + 2
            continue
        if oracle and char.lower() in {"q", "n"} and (index == 0 or not (text[index - 1].isalnum() or text[index - 1] in "_$#")):
            quote = index + (2 if text[index:index + 2].lower() == "nq" else 1)
            if (char.lower() == "q" or quote == index + 2) and quote + 1 < count and text[quote] == "'":
                opening = text[quote + 1]
                if opening.isspace() or opening == "'":
                    raise SqlScriptError("SQL_INVALID_QUOTE")
                closing = {"[": "]", "{": "}", "(": ")", "<": ">"}.get(opening, opening) + "'"
                end = text.find(closing, quote + 2)
                if end < 0:
                    raise SqlScriptError("SQL_INCOMPLETE_QUOTE")
                blank(index, end + 2)
                index = end + 2
                continue
        if char in "'\"" or mysql and char == "`":
            end = index + 1
            while end < count:
                if dialect in {"mysql", "oceanbase_mysql"} and text[end] == "\\" and end + 1 < count and text[end + 1] == char:
                    raise SqlScriptError("SQL_QUOTE_MODE_AMBIGUOUS")
                if text[end] == char:
                    if end + 1 < count and text[end + 1] == char:
                        end += 2
                        continue
                    break
                end += 1
            if end >= count:
                raise SqlScriptError("SQL_INCOMPLETE_QUOTE")
            blank(index, end + 1)
            index = end + 1
            continue
        if char == ";":
            append(index)
            start = index + 1
        index += 1
    append(count)
    return SqlScript(tuple(segments), "".join(mask))


def statement_at(sql: str, position: int, dialect: str) -> str:
    script = scan_sql(sql, dialect)
    if has_procedural_block(script.code):
        raise SqlScriptError("SQL_PROCEDURAL_SCRIPT_UNSUPPORTED")
    blocks = split_sql_blocks(sql, dialect, script=script)
    if not blocks:
        return ""
    position = max(0, min(int(position), len(sql)))
    for segment in blocks:
        if segment.start <= position <= segment.end:
            return segment.sql
    nearest = blocks[0]
    for segment in blocks:
        if segment.start <= position:
            nearest = segment
        else:
            break
    return nearest.sql


@dataclass(frozen=True, slots=True)
class _SqlToken:
    start: int
    end: int
    kind: str  # "WORD" | "VALUE" | "LPAREN" | "RPAREN" | "PUNCT"
    upper: str
    depth: int
    line: int


_SPLIT_STARTERS = frozenset({
    "SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE",
    "CREATE", "ALTER", "DROP", "TRUNCATE", "EXPLAIN",
    "SHOW", "DESCRIBE", "DESC", "CALL", "GRANT", "REVOKE",
})
_CONTINUATION_PUNCT = frozenset({"(", ",", "=", "+", "-", "*", "/", "<", ">", "!", "|", ".", ":"})
_CONTINUATION_PREV_WORDS = frozenset({
    "UNION", "INTERSECT", "MINUS", "EXCEPT",
    "AS", "FOR", "ON", "THEN", "DO", "OR", "AND", "NOT", "IN", "EXISTS",
    "INTO", "FROM", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "FULL", "CROSS", "NATURAL",
    "USING", "WHERE", "HAVING", "BY", "GROUP", "ORDER", "PARTITION",
    "SET", "VALUES", "WHEN", "ELSE", "CASE", "PLAN", "EXPLAIN", "KEY", "OF", "TO",
    "WITH", "RECURSIVE", "REPLACE", "MATERIALIZED", "TEMPORARY", "TEMP",
    "GLOBAL", "LOCAL", "UNIQUE", "PUBLIC", "FORCE", "NOFORCE",
    "EDITIONABLE", "NONEDITIONABLE", "DEFINER",
    "SELECT", "INSERT", "DELETE", "MERGE", "CREATE", "ALTER", "DROP",
    "TRUNCATE", "SHOW", "DESCRIBE", "CALL", "GRANT", "REVOKE",
    "IS", "LIKE", "BETWEEN", "START", "CONNECT", "LIMIT", "OFFSET", "FETCH",
    "TABLE", "VIEW", "INDEX", "SEQUENCE", "TRIGGER", "FUNCTION",
    "PROCEDURE", "PACKAGE", "BODY", "DATABASE", "SCHEMA",
})
_SET_OPERATORS = frozenset({"UNION", "INTERSECT", "MINUS", "EXCEPT"})
_DESC_NON_TARGET_NEXT = frozenset({
    "NULLS", "LIMIT", "FETCH", "OFFSET", "UNION", "INTERSECT", "MINUS", "EXCEPT", "FOR",
})


def _normalize_script_dialect(dialect: str) -> str:
    raw = str(dialect or "").strip().lower().replace("-", "_")
    if raw in {"mysql", "oceanbase_mysql", "ob_mysql"}:
        return "mysql"
    if raw in {"oracle", "oceanbase_oracle", "ob_oracle", "oceanbase", "ob", "dameng", "dm", "dm8"}:
        return "oracle"
    return "generic"


def _tokenize_segment(text: str, seg_start: int, seg_end: int, dialect: str) -> list[_SqlToken]:
    """Tokenize one semicolon-free SQL slice while keeping quoted values opaque."""
    norm = _normalize_script_dialect(dialect)
    mysql = norm in {"generic", "mysql"}
    explicit_mysql = norm == "mysql"
    oracle = norm in {"generic", "oracle"}
    tokens: list[_SqlToken] = []
    index = seg_start
    depth = 0
    line = 0
    while index < seg_end:
        ch = text[index]
        if ch.isspace():
            if ch == "\n":
                line += 1
            index += 1
            continue
        if text.startswith("--", index) or (mysql and ch == "#"):
            if ch == "-" and dialect in {"mysql", "oceanbase_mysql"} and index + 2 < seg_end and not text[index + 2].isspace():
                tokens.append(_SqlToken(index, index + 1, "PUNCT", "-", depth, line))
                index += 1
                continue
            nl = text.find("\n", index + (2 if ch == "-" else 1), seg_end)
            index = seg_end if nl < 0 else nl
            continue
        if text.startswith("/*", index):
            end_c = text.find("*/", index + 2, seg_end)
            stop = seg_end if end_c < 0 else end_c + 2
            line += text.count("\n", index, stop)
            index = stop
            continue
        if oracle and ch.lower() in {"q", "n"} and (
            index == seg_start or not (text[index - 1].isalnum() or text[index - 1] in "_$#")
        ):
            quote = index + (2 if text[index:index + 2].lower() == "nq" else 1)
            if (ch.lower() == "q" or quote == index + 2) and quote + 1 < seg_end and text[quote] == "'":
                opening = text[quote + 1]
                if not opening.isspace() and opening != "'":
                    closing = {"[": "]", "{": "}", "(": ")", "<": ">"}.get(opening, opening) + "'"
                    end_q = text.find(closing, quote + 2, seg_end)
                    stop = seg_end if end_q < 0 else end_q + 2
                    start_line = line
                    line += text.count("\n", index, stop)
                    tokens.append(_SqlToken(index, stop, "VALUE", "", depth, start_line))
                    index = stop
                    continue
        if ch in "'\"" or (mysql and ch == "`"):
            start_line = line
            end_q = index + 1
            while end_q < seg_end:
                c = text[end_q]
                if c == "\n":
                    line += 1
                if c == "\\" and explicit_mysql and ch in {"'", "`"} and end_q + 1 < seg_end:
                    if text[end_q + 1] == "\n":
                        line += 1
                    end_q += 2
                    continue
                if c == ch:
                    if end_q + 1 < seg_end and text[end_q + 1] == ch:
                        end_q += 2
                        continue
                    end_q += 1
                    break
                end_q += 1
            tokens.append(_SqlToken(index, end_q, "VALUE", "", depth, start_line))
            index = end_q
            continue
        if ch == "(":
            tokens.append(_SqlToken(index, index + 1, "LPAREN", "(", depth, line))
            depth += 1
            index += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            tokens.append(_SqlToken(index, index + 1, "RPAREN", ")", depth, line))
            index += 1
            continue
        if ch.isalpha() or ch == "_":
            end_w = index + 1
            while end_w < seg_end and (text[end_w].isalnum() or text[end_w] in "_$#"):
                end_w += 1
            tokens.append(_SqlToken(index, end_w, "WORD", text[index:end_w].upper(), depth, line))
            index = end_w
            continue
        if ch.isdigit():
            end_n = index + 1
            while end_n < seg_end and (text[end_n].isdigit() or text[end_n] == "."):
                end_n += 1
            tokens.append(_SqlToken(index, end_n, "VALUE", "", depth, line))
            index = end_n
            continue
        if ch == "；" and depth == 0:
            # Full-width semicolon from Chinese IME acts as a boundary hint.
            tokens.append(_SqlToken(index, index + 1, "PUNCT", "；", depth, line))
            index += 1
            continue
        tokens.append(_SqlToken(index, index + 1, "PUNCT", ch, depth, line))
        index += 1
    return tokens


def _split_unterminated_segment(
    text: str,
    code: str,
    seg_start: int,
    seg_end: int,
    dialect: str,
) -> list[SqlSegment]:
    """Split a semicolon-free SQL segment into individual top-level statements."""
    s = seg_start
    e = seg_end
    while s < e and text[s].isspace():
        s += 1
    while e > s and text[e - 1].isspace():
        e -= 1
    if s >= e:
        return []
    if has_procedural_block(code[s:e]):
        return [SqlSegment(text[s:e].strip(), s, e)]
    tokens = _tokenize_segment(text, s, e, dialect)
    if not tokens:
        return []

    spans: list[tuple[int, int]] = []
    stmt_start_idx = 0
    stmt_verb = tokens[0].upper if tokens[0].kind == "WORD" else ""
    cte_closed_paren = False
    cte_body_seen = False
    insert_source_seen = False
    explain_target_seen = False
    create_query_seen = False

    def _emit_span(start_i: int, end_i: int) -> None:
        while start_i <= end_i and tokens[start_i].kind == "PUNCT" and tokens[start_i].upper == "；":
            start_i += 1
        while end_i >= start_i and tokens[end_i].kind == "PUNCT" and tokens[end_i].upper == "；":
            end_i -= 1
        if start_i > end_i:
            return
        span_start = tokens[start_i].start
        span_end = tokens[end_i].end
        if span_start < span_end and text[span_start:span_end].strip():
            spans.append((span_start, span_end))

    for idx in range(1, len(tokens)):
        tok = tokens[idx]
        prev = tokens[idx - 1]
        prev2 = tokens[idx - 2] if idx >= 2 else None

        if tok.depth == 0 and prev.kind == "PUNCT" and prev.upper == "；":
            _emit_span(stmt_start_idx, idx - 2)
            stmt_start_idx = idx
            stmt_verb = tok.upper if tok.kind == "WORD" else ""
            cte_closed_paren = False
            cte_body_seen = False
            insert_source_seen = False
            explain_target_seen = False
            create_query_seen = False
            continue

        if tok.depth == 0 and tok.kind == "WORD" and tok.upper in _SPLIT_STARTERS and tok.line > prev.line:
            should_split = True
            if prev.kind == "PUNCT" and prev.upper in _CONTINUATION_PUNCT:
                should_split = False
            elif prev.kind == "WORD" and prev.upper in _CONTINUATION_PREV_WORDS:
                should_split = False
            elif (
                prev.kind == "WORD"
                and prev.upper in {"ALL", "DISTINCT"}
                and prev2 is not None
                and prev2.kind == "WORD"
                and prev2.upper in _SET_OPERATORS
            ):
                should_split = False
            elif stmt_verb == "WITH" and not cte_body_seen and tok.upper in {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE"}:
                should_split = False
            elif stmt_verb == "INSERT" and not insert_source_seen and tok.upper in {"SELECT", "WITH"}:
                should_split = False
            elif stmt_verb == "EXPLAIN" and not explain_target_seen and tok.upper in {"SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE"}:
                should_split = False
            elif stmt_verb == "MERGE" and tok.upper == "DELETE":
                nxt = tokens[idx + 1] if idx + 1 < len(tokens) else None
                if nxt is not None and nxt.kind == "WORD" and nxt.upper == "WHERE":
                    should_split = False
            elif stmt_verb == "CREATE" and not create_query_seen and tok.upper in {"SELECT", "WITH"} and prev.kind == "RPAREN" and tok.line == prev.line + 1:
                should_split = False
            elif tok.upper == "DESC":
                nxt = tokens[idx + 1] if idx + 1 < len(tokens) else None
                if (
                    nxt is None
                    or nxt.line != tok.line
                    or nxt.kind not in {"WORD", "VALUE"}
                    or nxt.upper in _DESC_NON_TARGET_NEXT
                ):
                    should_split = False

            if should_split:
                _emit_span(stmt_start_idx, idx - 1)
                stmt_start_idx = idx
                stmt_verb = tok.upper
                cte_closed_paren = False
                cte_body_seen = False
                insert_source_seen = False
                explain_target_seen = False
                create_query_seen = False
                continue

        if tok.depth == 0:
            if tok.kind == "RPAREN":
                cte_closed_paren = True
            elif tok.kind == "WORD":
                if stmt_verb == "WITH" and cte_closed_paren and not cte_body_seen and tok.upper in {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE"}:
                    cte_body_seen = True
                elif stmt_verb == "INSERT" and not insert_source_seen and tok.upper in {"VALUES", "SELECT", "WITH"}:
                    insert_source_seen = True
                elif stmt_verb == "EXPLAIN" and not explain_target_seen and tok.upper in {"SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE"}:
                    explain_target_seen = True
                elif stmt_verb == "CREATE" and not create_query_seen and tok.upper in {"SELECT", "WITH"}:
                    create_query_seen = True

    _emit_span(stmt_start_idx, len(tokens) - 1)
    return [SqlSegment(text[a:b].strip(), a, b) for a, b in spans]


def split_sql_blocks(
    sql: str,
    dialect: str = "generic",
    *,
    script: SqlScript | None = None,
) -> tuple[SqlSegment, ...]:
    """Return statement blocks split on semicolons and top-level semicolon-free boundaries."""
    text = str(sql or "")
    if not text.strip():
        return ()
    norm = _normalize_script_dialect(dialect)
    scanned = script if script is not None else scan_sql(text, norm)
    blocks: list[SqlSegment] = []
    for seg in scanned.segments:
        blocks.extend(_split_unterminated_segment(text, scanned.code, seg.start, seg.end, norm))
    return tuple(blocks)


def format_sql_with_semicolons(sql: str, dialect: str = "generic") -> str:
    """Ensure every top-level SQL statement ends with an English semicolon while preserving comments."""
    text = str(sql or "").strip()
    if not text:
        return ""
    norm = _normalize_script_dialect(dialect)
    try:
        script = scan_sql(text, norm)
    except SqlScriptError:
        cleaned = text.rstrip(";； \t\r\n")
        return (cleaned + ";") if cleaned else ""
    if has_procedural_block(script.code):
        if text.endswith(("/", ";")):
            return text
        return text.rstrip("； \t\r\n") + ";"
    blocks = split_sql_blocks(text, norm, script=script)
    if not blocks:
        cleaned = text.rstrip(";； \t\r\n")
        return (cleaned + ";") if cleaned else ""
    out = text
    for idx in range(len(blocks) - 1, -1, -1):
        seg = blocks[idx]
        gap_end = blocks[idx + 1].start if idx + 1 < len(blocks) else len(text)
        if ";" in script.code[seg.end:gap_end]:
            continue
        pos = seg.end
        n = len(out)
        while pos < n and out[pos] in " \t":
            pos += 1
        if pos < n and out[pos] == ";":
            continue
        if pos < n and out[pos] == "；":
            out = out[:pos] + ";" + out[pos + 1:]
        else:
            out = out[:seg.end] + ";" + out[seg.end:]
    return out.strip()


def has_procedural_block(code: str) -> bool:
    return re.search(
        r"(?is)(?:^|;)\s*(?:DELIMITER\b|DECLARE\b|BEGIN\b|WITH\s+(?:FUNCTION|PROCEDURE)\b|CREATE\s+(?:OR\s+REPLACE\s+)?"
        r"(?:(?:NON)?EDITIONABLE\s+)?(?:DEFINER\s*=\s*\S+\s+)?(?:PROCEDURE|FUNCTION|TRIGGER|EVENT|PACKAGE)\b)",
        code,
    ) is not None


def selected_procedural_sql(sql: str, provider: str) -> str | None:
    """Normalize only outer client terminators; never split a selected body.

    The vendor parses the complete statement. Ordinary SQL and WITH-local
    routine queries stay on their own paths, not this non-rowset block API.
    """
    if provider not in {"oracle", "oceanbase_oracle", "mysql", "oceanbase_mysql"}:
        raise SqlScriptError("BLOCK_PROVIDER_UNSUPPORTED")
    text = str(sql or "").strip()
    mysql = provider.endswith("mysql")
    delimiter = None
    lines = text.splitlines()
    if mysql and lines and re.fullmatch(r"(?i)DELIMITER\s+[^\s'\"`]{1,16}", lines[0].strip()):
        delimiter = lines.pop(0).strip().split(None, 1)[1]
        if lines and re.fullmatch(r"(?i)DELIMITER\s+;", lines[-1].strip()):
            lines.pop()
        text = "\n".join(lines).strip()
        if not text.endswith(delimiter):
            raise SqlScriptError("BLOCK_CLIENT_TERMINATOR_MISSING")
        text = text[:-len(delimiter)].rstrip()
    if not mysql and lines and lines[-1].strip() == "/":
        text = "\n".join(lines[:-1]).strip()
    code = scan_sql(text, provider).code.strip()
    if not has_procedural_block(code) or re.match(r"(?is)^WITH\b", code):
        if delimiter is not None:
            raise SqlScriptError("BLOCK_BODY_REQUIRED")
        return None
    if not re.match(r"(?is)^(?:CREATE\b|DECLARE\b|BEGIN\b)", code):
        raise SqlScriptError("BLOCK_BODY_REQUIRED")
    if re.match(r"(?is)^(?:DECLARE|BEGIN)\b", code) and not re.search(r"(?is)\bEND(?:\s+[\w$#]+)?\s*;?\s*$", code):
        raise SqlScriptError("BLOCK_INCOMPLETE")
    return text
