"""
Wrapper PostgreSQL (asyncpg) compatible avec l'interface aiomysql du projet.

Objectif : permettre de remplacer la base MySQL par Supabase (PostgreSQL)
sans modifier les 269 appels `execute()` existants dans le code.

Ce module expose la même interface que `database.database` :
    - get_db_connection()  → async context manager retournant une connexion
    - conn.cursor()        → async context manager retournant un curseur
    - cur.execute(sql, params)  → convertit automatiquement %s → $1, $2, ...
    - cur.fetchone() / fetchall()  → tuples par défaut, dict avec DictCursor
    - cur.lastrowid        → clé retournée par INSERT ... RETURNING
    - DictCursor / SSCursor → marqueurs compatibles avec le code existant

Conversion automatique des spécificités MySQL :
    %s                          → $1, $2, ...
    `identifiant`               → "identifiant"
    INSERT IGNORE INTO t        → INSERT INTO t ... ON CONFLICT DO NOTHING
    ON DUPLICATE KEY UPDATE     → ON CONFLICT (pk) DO UPDATE SET col = EXCLUDED.col
    GROUP_CONCAT(x SEPARATOR s) → STRING_AGG(x, s)
    GROUP_CONCAT(DISTINCT x)    → STRING_AGG(DISTINCT x, ',')
    TIMESTAMPDIFF(SECOND,a,b)   → EXTRACT(EPOCH FROM (b - a))::int
    IF(cond, a, b)              → CASE WHEN cond THEN a ELSE b END
    NOW()                       → CURRENT_TIMESTAMP
    TRUE / FALSE                → 1 / 0 pour les colonnes smallint du schéma
    JSON_ARRAYAGG / JSON_OBJECT → json_agg / json_build_object
    LIMIT x, y                  → LIMIT y OFFSET x
    SHOW TABLES                 → SELECT table_name FROM information_schema.tables ...

Usage : remplacer
    from database.database import get_db_connection
par
    from database.postgres import get_db_connection
(ou définir DB_BACKEND=postgres pour un switch automatique via database.py).

Les tables doivent déjà exister dans Supabase (aucune création de schéma).
"""
import asyncio
import os
import re
from typing import Any, Optional

import asyncpg

# ---------------------------------------------------------------------------
# Configuration (mêmes variables d'environnement que MySQL, port PG par défaut)
# ---------------------------------------------------------------------------
PG_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "5432")),
    "database": os.getenv("DB_NAME", "m3c_database"),
    "user": os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", ""),
}

_PG_POOL: Optional[asyncpg.Pool] = None
_PG_POOL_LOOP: Optional[asyncio.AbstractEventLoop] = None


async def _get_pg_pool() -> asyncpg.Pool:
    global _PG_POOL, _PG_POOL_LOOP
    loop = asyncio.get_running_loop()
    if _PG_POOL is None or _PG_POOL.is_closing() or _PG_POOL_LOOP is not loop:
        if _PG_POOL is not None and not _PG_POOL.is_closing():
            await _PG_POOL.close()
        _PG_POOL = await asyncpg.create_pool(
            host=PG_CONFIG["host"],
            port=PG_CONFIG["port"],
            database=PG_CONFIG["database"],
            user=PG_CONFIG["user"],
            password=PG_CONFIG["password"],
            min_size=1,
            max_size=20,
        )
        _PG_POOL_LOOP = loop
    return _PG_POOL


# ---------------------------------------------------------------------------
# Marqueurs de curseur (compatibilité avec aiomysql.DictCursor / SSCursor)
# ---------------------------------------------------------------------------
class DictCursor:
    """Marqueur : en asyncpg, toutes les lignes sont retournées sous forme de dict."""


class SSCursor:
    """Marqueur : non nécessaire en asyncpg (fetch par lots natif via fetch())."""


# ---------------------------------------------------------------------------
# Conversion des requêtes MySQL → PostgreSQL
# ---------------------------------------------------------------------------

def _convert_placeholders(query: str) -> str:
    """Remplace les placeholders %s par $1, $2, ... en ignorant ceux
    situés à l'intérieur de chaînes littérales (quotes simples)."""
    result = []
    i = 0
    n = len(query)
    counter = 0
    in_string = False
    while i < n:
        ch = query[i]
        if in_string:
            result.append(ch)
            if ch == "'":
                if i + 1 < n and query[i + 1] == "'":
                    result.append("'")
                    i += 2
                    continue
                in_string = False
            i += 1
            continue
        if ch == "'":
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == "%" and i + 1 < n and query[i + 1] == "s":
            counter += 1
            result.append(f"${counter}")
            i += 2
            continue
        result.append(ch)
        i += 1
    return "".join(result)


def _convert_backticks(query: str) -> str:
    return query.replace("`", '"')


def _convert_reserved_tables(query: str) -> str:
    return re.sub(
        r"\b(FROM|JOIN|INTO|UPDATE|TABLE)\s+user\b",
        lambda match: f'{match.group(1)} "user"',
        query,
        flags=re.IGNORECASE,
    )


def _convert_text_id_comparisons(query: str) -> str:
    text_columns = {"target_id", "source_id"}
    pattern = re.compile(r"\b(?P<left>\w+\.\w+)\s*=\s*(?P<right>\w+\.\w+)\b")

    def replace(match: re.Match) -> str:
        left = match.group("left")
        right = match.group("right")
        left_is_text = left.rsplit(".", 1)[1].lower() in text_columns
        right_is_text = right.rsplit(".", 1)[1].lower() in text_columns
        if left_is_text == right_is_text:
            return match.group(0)
        if left_is_text:
            return f"{left} = CONCAT({right}, '')"
        return f"CONCAT({left}, '') = {right}"

    return pattern.sub(replace, query)


def _convert_double_quoted_strings(query: str) -> str:
    pattern = re.compile(
        r"(?P<prefix>=|!=|<>|<=|>=|<|>|\bLIKE\b)\s*\"(?P<value>(?:[^\"]|\"\")+)\"",
        re.IGNORECASE,
    )

    def replace(match: re.Match) -> str:
        value = match.group("value").replace('""', '"').replace("'", "''")
        return f"{match.group('prefix')} '{value}'"

    return pattern.sub(replace, query)


def _convert_having_aliases(query: str) -> str:
    match = re.search(r"\bHAVING\b", query, re.IGNORECASE)
    if not match:
        return query
    end_match = re.search(r"\bORDER\s+BY\b|\bLIMIT\b|;", query[match.end():], re.IGNORECASE)
    end = match.end() + end_match.start() if end_match else len(query)
    clause = query[match.end():end]
    replacements = {
        "observation_count": "COUNT(DISTINCT o.id)",
        "interest_weight": "COALESCE(uit.weight, 0)",
    }
    for alias, expression in replacements.items():
        clause = re.sub(rf"\b{alias}\b", expression, clause, flags=re.IGNORECASE)
    return query[:match.end()] + clause + query[end:]


def _convert_group_concat(query: str) -> str:
    def convert_inner(inner: str) -> str:
        sep_m = re.search(r"SEPARATOR\s+('(?:[^']|'')*'|\"[^\"]*\")", inner, re.IGNORECASE)
        if sep_m:
            separator = sep_m.group(1)[1:-1].replace("''", "'")
            expr = inner[: sep_m.start()].strip().rstrip(",").strip()
        else:
            separator = ","
            expr = inner.strip()
        distinct = ""
        if expr.upper().startswith("DISTINCT "):
            distinct = "DISTINCT "
            expr = expr[8:].strip()
        if not expr.upper().startswith("CONCAT("):
            expr = f"CONCAT({expr}, '')"
        separator_sql = "'" + separator.replace("'", "''") + "'"
        return f"STRING_AGG({distinct}{expr}, {separator_sql})"

    result = []
    cursor = 0
    search_pos = 0
    while True:
        match = re.search(r"\bGROUP_CONCAT\s*\(", query[search_pos:], re.IGNORECASE)
        if not match:
            result.append(query[cursor:])
            break
        start = search_pos + match.start()
        opening = search_pos + match.end() - 1
        result.append(query[cursor:start])
        depth = 1
        quote = None
        index = opening + 1
        while index < len(query) and depth:
            char = query[index]
            if quote:
                if char == quote:
                    if index + 1 < len(query) and query[index + 1] == quote:
                        index += 2
                        continue
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            index += 1
        if depth:
            result.append(query[start:])
            break
        result.append(convert_inner(query[opening + 1:index - 1]))
        cursor = index
        search_pos = index
    return "".join(result)


def _convert_timestampdiff(query: str) -> str:
    def _repl(m):
        unit = m.group(1).upper()
        a = m.group(2).strip()
        b = m.group(3).strip()
        if unit in ("SECOND", "SECONDS"):
            return f"EXTRACT(EPOCH FROM ({b} - {a}))::int"
        if unit in ("MINUTE", "MINUTES"):
            return f"(EXTRACT(EPOCH FROM ({b} - {a})) / 60)::int"
        if unit in ("HOUR", "HOURS"):
            return f"(EXTRACT(EPOCH FROM ({b} - {a})) / 3600)::int"
        if unit in ("DAY", "DAYS"):
            return f"(EXTRACT(EPOCH FROM ({b} - {a})) / 86400)::int"
        return f"EXTRACT(EPOCH FROM ({b} - {a}))::int"

    return re.sub(
        r"TIMESTAMPDIFF\s*\(\s*(\w+)\s*,\s*([^,]+)\s*,\s*([^)]+)\)",
        _repl,
        query,
        flags=re.IGNORECASE,
    )


def _convert_if(query: str) -> str:
    """Convertit IF(cond, a, b) imbriqués en CASE WHEN ... (parcours depuis la fin)."""
    out = query
    while True:
        m = re.search(r"\bIF\s*\(", out, re.IGNORECASE)
        if not m:
            break
        start = m.end()
        depth = 1
        i = start
        in_str = False
        while i < len(out) and depth > 0:
            c = out[i]
            if in_str:
                if c == "'":
                    if i + 1 < len(out) and out[i + 1] == "'":
                        i += 2
                        continue
                    in_str = False
            else:
                if c == "'":
                    in_str = True
                elif c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
            i += 1
        if depth != 0:
            break
        inner = out[start : i - 1]
        parts = []
        depth = 0
        in_str = False
        cur = []
        for c in inner:
            if in_str:
                cur.append(c)
                if c == "'":
                    in_str = False
                continue
            if c == "'":
                in_str = True
                cur.append(c)
            elif c == "(":
                depth += 1
                cur.append(c)
            elif c == ")":
                depth -= 1
                cur.append(c)
            elif c == "," and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(c)
        parts.append("".join(cur).strip())
        if len(parts) != 3:
            break
        cond, a, b = parts
        replacement = f"CASE WHEN {cond} THEN {a} ELSE {b} END"
        out = out[: m.start()] + replacement + out[i:]
    return out


def _convert_on_duplicate(query: str, pk_cache: dict) -> str:
    """Convertit ON DUPLICATE KEY UPDATE col = VALUES(col), ...
    en ON CONFLICT (pk) DO UPDATE SET col = EXCLUDED.col."""
    m = re.search(r"\bON\s+DUPLICATE\s+KEY\s+UPDATE\s+(.+)$", query, re.IGNORECASE | re.DOTALL)
    if not m:
        return query
    assignments = m.group(1).strip().rstrip(";").strip()
    insert_m = re.search(r"\bINSERT\s+(?:IGNORE\s+)?INTO\s+[\"`]?(\w+)[\"`]?", query, re.IGNORECASE)
    table = insert_m.group(1) if insert_m else None
    pk = pk_cache.get(table) if table else None
    if not pk:
        pk = _guess_pk(table)
        if table and pk:
            pk_cache[table] = pk
    if not pk:
        pk = ("id",)
    set_clause = re.sub(
        r"\bVALUES\s*\(\s*[\"`]?(\w+)[\"`]?\s*\)",
        lambda match: f'EXCLUDED."{match.group(1)}"',
        assignments,
        flags=re.IGNORECASE,
    )
    pk_columns = ", ".join(f'"{column}"' for column in pk)
    conflict = f"ON CONFLICT ({pk_columns}) DO UPDATE SET {set_clause}"
    return query[: m.start()] + conflict + query[m.end():]


def _convert_insert_ignore(query: str) -> str:
    """INSERT IGNORE INTO t (...) VALUES (...) → INSERT INTO t (...) VALUES (...) ON CONFLICT DO NOTHING"""
    if re.search(r"\bINSERT\s+IGNORE\s+INTO\b", query, re.IGNORECASE):
        q = re.sub(r"\bINSERT\s+IGNORE\s+INTO\b", "INSERT INTO", query, flags=re.IGNORECASE)
        if not re.search(r"\bON\s+CONFLICT\b", q, re.IGNORECASE):
            q = q.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
            if q.endswith("ON CONFLICT DO NOTHING"):
                pass
        return q
    return query


def _convert_limit_offset(query: str) -> str:
    def _repl(m):
        a = m.group(1).strip()
        b = m.group(2).strip()
        return f"LIMIT {b} OFFSET {a}"

    return re.sub(r"\bLIMIT\s+(\d+|\$\d+|%s)\s*,\s*(\d+|\$\d+|%s)\b", _repl, query, flags=re.IGNORECASE)


def _convert_show_tables(query: str) -> str:
    if re.match(r"\s*SHOW\s+TABLES\s*;?\s*$", query, re.IGNORECASE):
        return "SELECT table_name AS Tables_in_db FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name"
    return query


def _convert_now(query: str) -> str:
    return re.sub(r"\bNOW\s*\(\s*\)", "CURRENT_TIMESTAMP", query, flags=re.IGNORECASE)


def _convert_json_functions(query: str) -> str:
    replacements = (
        (r"\bJSON_ARRAYAGG\s*\(", "json_agg("),
        (r"\bJSON_OBJECT\s*\(", "json_build_object("),
        (r"\bJSON_ARRAY\s*\(", "json_build_array("),
    )
    for pattern, replacement in replacements:
        query = re.sub(pattern, replacement, query, flags=re.IGNORECASE)
    return query


def _convert_smallint_boolean_literals(query: str) -> str:
    result = []
    index = 0
    quote = None
    while index < len(query):
        char = query[index]
        if quote:
            result.append(char)
            if char == quote:
                if index + 1 < len(query) and query[index + 1] == quote:
                    result.append(query[index + 1])
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            result.append(char)
            index += 1
            continue
        for literal, replacement in (("TRUE", "1"), ("FALSE", "0")):
            end = index + len(literal)
            before_ok = index == 0 or not (query[index - 1].isalnum() or query[index - 1] == "_")
            after_ok = end <= len(query) and (end == len(query) or not (query[end].isalnum() or query[end] == "_"))
            if query[index:end].upper() == literal and before_ok and after_ok:
                result.append(replacement)
                index = end
                break
        else:
            result.append(char)
            index += 1
    return "".join(result)


_PK_CACHE: dict = {}
_TABLE_PKS = {
    "user_profile_info": ("user_id",),
    "user_mistral_api_keys": ("user_id",),
    "user_knowledge_states": ("user_id", "knowledge_id"),
}


def _guess_pk(table: Optional[str]) -> Optional[tuple]:
    if not table:
        return None
    return _TABLE_PKS.get(table, ("id",))


def _convert_text_id_parameters(query: str, params: list) -> list:
    converted = list(params)
    pattern = re.compile(
        r"(?:\b(?:\w+\.)?(?:target_id|source_id)\s*=\s*%s"
        r"|%s\s*=\s*(?:\w+\.)?(?:target_id|source_id)\b)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(query):
        placeholder = match.start() + match.group(0).index("%s")
        index = query[:placeholder].count("%s")
        if index >= len(converted):
            continue
        value = converted[index]
        if isinstance(value, int) and not isinstance(value, bool):
            converted[index] = str(value)
    return converted


_INTEGER_PARAMETER_COLUMNS = {
    "document_id",
    "resource_id",
    "item_id",
    "knowledge_id",
    "theme_id",
    "entity_id",
    "question_id",
    "answer_id",
    "property_id",
    "strategy_id",
    "observation_id",
    "reference_id",
    "owner_id",
    "parent_id",
}
_INTEGER_ID_TABLES = {
    "text_documents",
    "resource",
    "media",
    "value",
    "knowledge_items",
    "themes",
    "entities",
    "user",
    "observations",
    "llm_interpretations",
    "user_model_history",
}


def _convert_integer_id_parameters(query: str, params: list) -> list:
    converted = list(params)
    aliases = {}
    keywords = {"WHERE", "ON", "GROUP", "ORDER", "LIMIT", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS", "SET", "VALUES", "RETURNING"}
    for match in re.finditer(
        r"\b(?:FROM|JOIN|UPDATE|INTO)\s+`?(\w+)`?(?:\s+(?:AS\s+)?(\w+))?",
        query,
        re.IGNORECASE,
    ):
        table = match.group(1)
        alias = match.group(2)
        if alias and alias.upper() not in keywords:
            aliases[alias] = table
        else:
            aliases[table] = table

    columns = "|".join(sorted(_INTEGER_PARAMETER_COLUMNS | {"id"}, key=len, reverse=True))
    pattern = re.compile(
        rf"\b(?P<column>(?:\w+\.)?(?:{columns}))\s*=\s*%s"
        rf"|%s\s*=\s*(?P<reverse>(?:\w+\.)?(?:{columns}))\b",
        re.IGNORECASE,
    )
    for match in pattern.finditer(query):
        column = match.group("column") or match.group("reverse")
        column_name = column.rsplit(".", 1)[-1].lower()
        if column_name == "id":
            qualifier = column.rsplit(".", 1)[0] if "." in column else None
            if qualifier:
                is_integer = aliases.get(qualifier) in _INTEGER_ID_TABLES
            else:
                is_integer = bool(set(aliases.values()) & _INTEGER_ID_TABLES)
        else:
            is_integer = column_name in _INTEGER_PARAMETER_COLUMNS
        if not is_integer:
            continue
        placeholder = match.start() + match.group(0).index("%s")
        index = query[:placeholder].count("%s")
        if index >= len(converted) or not isinstance(converted[index], str):
            continue
        try:
            converted[index] = int(converted[index])
        except ValueError:
            pass
    return converted


def convert_query(query: str) -> str:
    """Convertit une requête MySQL en requête PostgreSQL compatible asyncpg."""
    q = query
    q = _convert_show_tables(q)
    q = _convert_double_quoted_strings(q)
    q = _convert_backticks(q)
    q = _convert_reserved_tables(q)
    q = _convert_text_id_comparisons(q)
    q = _convert_having_aliases(q)
    q = _convert_group_concat(q)
    q = _convert_timestampdiff(q)
    q = _convert_if(q)
    q = _convert_on_duplicate(q, _PK_CACHE)
    q = _convert_insert_ignore(q)
    q = _convert_limit_offset(q)
    q = _convert_now(q)
    q = _convert_json_functions(q)
    q = _convert_smallint_boolean_literals(q)
    q = _convert_placeholders(q)
    return q


# ---------------------------------------------------------------------------
# Curseur compatible aiomysql
# ---------------------------------------------------------------------------
class _PgCursor:
    def __init__(self, conn: asyncpg.Connection, as_dict: bool = False):
        self._conn = conn
        self._as_dict = as_dict
        self._result: Any = None
        self._rows: list = []
        self._idx = 0
        self._lastrowid: Optional[int] = None
        self.rowcount = 0

    async def execute(self, query: str, args: Any = None) -> None:
        params = _convert_text_id_parameters(query, list(args) if args else [])
        params = _convert_integer_id_parameters(query, params)
        pg_query = convert_query(query)
        insert_m = re.match(r"\s*INSERT\s+INTO\s+\"?(\w+)\"?", pg_query, re.IGNORECASE)
        is_insert = insert_m is not None
        has_returning = "RETURNING" in pg_query.upper()
        self._lastrowid = None
        if is_insert and not has_returning:
            stripped = pg_query.rstrip()
            semicolon = ";" if stripped.endswith(";") else ""
            pg_query = stripped.rstrip(";").rstrip() + " RETURNING *" + semicolon
        self._result = await self._conn.fetch(pg_query, *params)
        self._rows = [dict(r) if self._as_dict else tuple(r) for r in self._result]
        self._idx = 0
        self.rowcount = len(self._rows) if self._rows else 0
        if is_insert and self._result:
            record = self._result[0]
            keys = list(record.keys())
            table = insert_m.group(1)
            candidates = list(_guess_pk(table) or ()) + [key for key in keys if key.endswith("_id")]
            for column in candidates:
                if column in keys:
                    value = record[column]
                    if isinstance(value, int):
                        self._lastrowid = value
                        break

    async def executemany(self, query: str, args_seq: Any) -> None:
        pg_query = convert_query(query)
        await self._conn.executemany(pg_query, [list(a) for a in args_seq])

    async def fetchone(self) -> Optional[Any]:
        if self._idx < len(self._rows):
            row = self._rows[self._idx]
            self._idx += 1
            return row
        return None

    async def fetchall(self) -> list:
        rows = self._rows[self._idx:]
        self._idx = len(self._rows)
        return rows

    async def fetchmany(self, size: int = 1) -> list:
        rows = self._rows[self._idx : self._idx + size]
        self._idx += len(rows)
        return rows

    @property
    def lastrowid(self) -> Optional[int]:
        return self._lastrowid

    def __await__(self):
        async def return_self():
            return self

        return return_self().__await__()

    async def close(self) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()
        return False


# ---------------------------------------------------------------------------
# Connexion compatible aiomysql (pool + context manager)
# ---------------------------------------------------------------------------
class _PooledPgConnection:
    def __init__(self, conn: asyncpg.Connection, pool: asyncpg.Pool):
        self._conn = conn
        self._pool = pool

    def cursor(self, cursor_factory: Any = None) -> _PgCursor:
        as_dict = getattr(cursor_factory, "__name__", None) == "DictCursor"
        return _PgCursor(self._conn, as_dict=as_dict)

    async def execute_script(self, sql: str) -> None:
        """Exécute un script SQL multi-instructions (DDL, etc.).

        Utilise asyncpg.Connection.execute() qui supporte plusieurs
        instructions séparées par des points-virgules.
        """
        await self._conn.execute(sql)

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self._pool.release(self._conn)
        return False


async def get_db_connection() -> _PooledPgConnection:
    pool = await _get_pg_pool()
    conn = await pool.acquire()
    return _PooledPgConnection(conn, pool)


async def connect(**kwargs) -> _PooledPgConnection:
    """Équivalent de aiomysql.connect() pour les appels directs."""
    pool = await _get_pg_pool()
    conn = await pool.acquire()
    return _PooledPgConnection(conn, pool)
