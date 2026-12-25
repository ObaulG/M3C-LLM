"""
Export léger de la base M3C pour un hébergement allégé.

Crée une copie de la base source dans une base dédiée (par défaut
`<DB_NAME>_light`) :

- les tables exclues (par défaut `fulltext_search`, `reference_metadata`,
  `log`, `job`) ne sont pas copiées ;
- la table `value` est filtrée pour ne conserver que les entrées dont le
  `resource_id` est présent dans `text_documents.source_id` (documents
  effectivement indexés pour le RAG), et dont le `property_id` n'est pas
  dans la liste des propriétés exclues (par défaut 185 = "text",
  redondante avec 214 = "extracted_text" sur les documents exploités) ;
- la colonne `content` de `text_documents` (texte intégral recopié, jamais
  lu par le code) est supprimée de la copie ;
- toutes les autres tables et les vues sont copiées telles quelles.

La copie est réalisée intégralement en SQL (CREATE TABLE + INSERT ... SELECT
entre bases sur le même serveur) : aucune donnée ne transite par Python.

Un dump portable (.sql) de la base allégée est produit par défaut via
mysqldump (`<light_db>.sql` ; chemin modifiable avec `--dump`, dump
désactivable avec `--no-dump`, binaire localisable avec `--mysqldump`),
pour un chargement sur un autre serveur.

Usage :
    python -m app.database.export_lightweight_db
    python -m app.database.export_lightweight_db --light-db m3c_light --dump backups/m3c_light.sql
    python -m app.database.export_lightweight_db --exclude-tables media --exclude-property-ids 185,999
    python -m app.database.export_lightweight_db --keep-all-tables --force
    python -m app.database.export_lightweight_db --mysqldump-docker llmagents-mysql  # mysqldump via le conteneur MySQL

Configuration (variables d'environnement, identiques à app/database/database.py) :
    DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD
"""

import argparse
import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional, Set

import aiomysql

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "3306")),
    "user": os.getenv("DB_USER", "OBL"),
    "password": os.getenv("DB_PASSWORD", "azerty"),
    "charset": "utf8mb4",
}

VALUE_TABLE = "value"
RAG_TABLE = "text_documents"

DEFAULT_EXCLUDED_TABLES: Set[str] = {"fulltext_search", "reference_metadata", "log", "job"}
DEFAULT_EXCLUDED_PROPERTY_IDS: Set[int] = {185}
DEFAULT_RAG_DROP_COLUMNS: Set[str] = {"content"}


def _q(db: str, table: str) -> str:
    return f"`{db}`.`{table}`"


async def _fetch_all(conn, query: str, args=()) -> List[tuple]:
    if hasattr(conn, "acquire"):
        # aiomysql Pool : acquérir une connexion du pool
        async with conn.acquire() as acquired:
            return await _fetch_all(acquired, query, args)
    async with conn.cursor() as cur:
        await cur.execute(query, args)
        return await cur.fetchall()


async def _table_exists(conn, db: str, table: str) -> bool:
    rows = await _fetch_all(
        conn,
        "SELECT 1 FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND TABLE_TYPE = 'BASE TABLE'",
        (db, table),
    )
    return bool(rows)


async def _columns(conn, db: str, table: str) -> set:
    rows = await _fetch_all(
        conn,
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
        (db, table),
    )
    return {row[0] for row in rows}


async def _list_tables(conn, db: str) -> List[str]:
    rows = await _fetch_all(
        conn,
        "SELECT TABLE_NAME FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME",
        (db,),
    )
    return [row[0] for row in rows]


async def _list_views(conn, db: str) -> List[str]:
    rows = await _fetch_all(
        conn,
        "SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME",
        (db,),
    )
    return [row[0] for row in rows]


async def _db_charset(conn, db: str) -> tuple:
    rows = await _fetch_all(
        conn,
        "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME "
        "FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s",
        (db,),
    )
    if not rows:
        return "utf8mb4", "utf8mb4_unicode_ci"
    return rows[0][0] or "utf8mb4", rows[0][1] or "utf8mb4_unicode_ci"


async def _build_value_filter(conn, src_db: str, excluded_property_ids: Set[int]) -> Optional[str]:
    """
    Construit la condition SQL de conservation des lignes de `value` :
    le resource_id doit être présent dans `text_documents.source_id`
    (document indexé pour le RAG), et le `property_id` ne doit pas être
    exclu.
    Retourne None si aucun filtre ne s'applique (on conserve tout).
    """
    keep = []

    if await _table_exists(conn, src_db, RAG_TABLE):
        keep.append(
            f"EXISTS (SELECT 1 FROM {_q(src_db, RAG_TABLE)} td "
            f"WHERE td.source_id = CAST(v.resource_id AS CHAR))"
        )
    if excluded_property_ids:
        placeholders = ", ".join(str(pid) for pid in sorted(excluded_property_ids))
        keep.append(f"v.property_id NOT IN ({placeholders})")

    if not keep:
        return None
    return " AND ".join(keep)


async def export_lightweight(
    src_db: str,
    light_db: str,
    excluded_tables: Set[str],
    excluded_property_ids: Set[int],
    force: bool = False,
    dump_path: Optional[str] = None,
    rag_drop_columns: Optional[Set[str]] = None,
    mysqldump_path: Optional[str] = None,
    mysqldump_docker: Optional[str] = None,
) -> None:
    src_pool = await aiomysql.create_pool(**DB_CONFIG, db=src_db, autocommit=True)
    try:
        tables = await _list_tables(src_pool, src_db)
        if not tables:
            raise SystemExit(f"Aucune table trouvée dans la base source `{src_db}`.")
        views = await _list_views(src_pool, src_db)
        skipped = sorted(set(tables) & excluded_tables)
        tables = [t for t in tables if t not in excluded_tables]
        print(f"Base source `{src_db}` : {len(tables)} tables à copier, {len(skipped)} ignorées ({', '.join(skipped) or 'aucune'}), {len(views)} vues.")

        value_filter = None
        if VALUE_TABLE in tables:
            value_filter = await _build_value_filter(src_pool, src_db, excluded_property_ids)
            if value_filter is None:
                print(f"Aucun filtre applicable : table `{VALUE_TABLE}` copiée sans filtre.")
            else:
                print(f"Filtre appliqué sur `{VALUE_TABLE}` :\n  {value_filter}")
        else:
            print(f"Table `{VALUE_TABLE}` absente ou ignorée : copie standard.")

        exists = await _fetch_all(
            src_pool,
            "SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s",
            (light_db,),
        )
        if exists and not force:
            raise SystemExit(
                f"La base `{light_db}` existe déjà : rien n'a été modifié. "
                f"Relancez avec --force pour la réécraser."
            )

        charset, collation = await _db_charset(src_pool, src_db)

        async with src_pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SET FOREIGN_KEY_CHECKS = 0")
                await cur.execute(f"DROP DATABASE IF EXISTS `{light_db}`")
                await cur.execute(
                    f"CREATE DATABASE `{light_db}` CHARACTER SET {charset} COLLATE {collation}"
                )

        light_pool = await aiomysql.create_pool(**DB_CONFIG, db=light_db, autocommit=True)
        try:
            rag_columns = await _columns(src_pool, src_db, RAG_TABLE) if RAG_TABLE in tables else set()
            rag_drop_columns = (rag_drop_columns or set()) & rag_columns
            if rag_drop_columns:
                print(f"Colonnes supprimées de `{RAG_TABLE}` : {', '.join(sorted(rag_drop_columns))}.")
            for table in tables:
                async with src_pool.acquire() as src_conn:
                    async with src_conn.cursor() as cur:
                        await cur.execute(f"SHOW CREATE TABLE {_q(src_db, table)}")
                        ddl = (await cur.fetchone())[1]
                async with light_pool.acquire() as light_conn:
                    async with light_conn.cursor() as cur:
                        # FOREIGN_KEY_CHECKS est scoped à la session : le désactiver
                        # sur chaque connexion du pool cible, sinon la création d'une
                        # table avec FK vers une table copiée plus tard échoue (erreur 1824)
                        await cur.execute("SET FOREIGN_KEY_CHECKS = 0")
                        await cur.execute(ddl)
                        if table == VALUE_TABLE and value_filter is not None:
                            await cur.execute(
                                f"INSERT INTO {_q(light_db, table)} "
                                f"SELECT v.* FROM {_q(src_db, table)} v WHERE {value_filter}"
                            )
                        elif table == RAG_TABLE and rag_drop_columns:
                            await cur.execute(
                                f"ALTER TABLE {_q(light_db, table)} "
                                + ", ".join(f"DROP COLUMN `{c}`" for c in sorted(rag_drop_columns))
                            )
                            kept_cols = [c for c in sorted(rag_columns) if c not in rag_drop_columns]
                            col_list = ", ".join(f"`{c}`" for c in kept_cols)
                            await cur.execute(
                                f"INSERT INTO {_q(light_db, table)} ({col_list}) "
                                f"SELECT {col_list} FROM {_q(src_db, table)}"
                            )
                        else:
                            await cur.execute(
                                f"INSERT INTO {_q(light_db, table)} SELECT * FROM {_q(src_db, table)}"
                            )
                print(f"  table `{table}` copiée.")

            for view in views:
                async with src_pool.acquire() as src_conn:
                    async with src_conn.cursor() as cur:
                        await cur.execute(f"SHOW CREATE VIEW {_q(src_db, view)}")
                        ddl = (await cur.fetchone())[1]
                try:
                    async with light_pool.acquire() as light_conn:
                        async with light_conn.cursor() as cur:
                            await cur.execute("SET FOREIGN_KEY_CHECKS = 0")
                            await cur.execute(ddl)
                    print(f"  vue `{view}` copiée.")
                except Exception as e:
                    print(f"  vue `{view}` ignorée (dépendance indisponible) : {e}")

            async with light_pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SET FOREIGN_KEY_CHECKS = 1")

            if VALUE_TABLE in tables:
                total = await _fetch_all(src_pool, f"SELECT COUNT(*) FROM {_q(src_db, VALUE_TABLE)}")
                kept = await _fetch_all(light_pool, f"SELECT COUNT(*) FROM {_q(light_db, VALUE_TABLE)}")
                print(
                    f"Table `{VALUE_TABLE}` : {kept[0][0]} lignes conservées sur {total[0][0]} "
                    f"({total[0][0] - kept[0][0]} supprimées)."
                )
        finally:
            light_pool.close()
            await light_pool.wait_closed()

        print(f"Base allégée `{light_db}` créée ({len(tables)} tables, {len(views)} vues).")
    finally:
        src_pool.close()
        await src_pool.wait_closed()

    if dump_path:
        _dump(light_db, dump_path, mysqldump_path, mysqldump_docker)


def _find_mysqldump(explicit_path: Optional[str] = None) -> Optional[str]:
    if explicit_path:
        return explicit_path if Path(explicit_path).is_file() else None
    found = shutil.which("mysqldump")
    if found:
        return found
    if os.name == "nt":
        # Installations MySQL par défaut sur Windows (version la plus haute d'abord)
        import glob
        candidates = glob.glob(r"C:\Program Files\MySQL\MySQL Server *\bin\mysqldump.exe")
        candidates += glob.glob(r"C:\Program Files (x86)\MySQL\MySQL Server *\bin\mysqldump.exe")
        candidates.sort(reverse=True)
        if candidates:
            return candidates[0]
    return None


def _dump(
    light_db: str,
    dump_path: str,
    mysqldump_path: Optional[str] = None,
    mysqldump_docker: Optional[str] = None,
) -> None:
    Path(dump_path).parent.mkdir(parents=True, exist_ok=True)
    if mysqldump_docker:
        # mysqldump existe dans le conteneur MySQL, pas sur le poste client :
        # on l'exécute via `docker exec` (connexion en 127.0.0.1 dans le conteneur)
        cmd = [
            "docker", "exec", "-e", f"MYSQL_PWD={DB_CONFIG['password']}",
            mysqldump_docker, "mysqldump",
            "--host=127.0.0.1",
            f"--port={DB_CONFIG['port']}",
            f"--user={DB_CONFIG['user']}",
            "--default-character-set=utf8mb4",
            "--no-tablespaces",
            "--databases",
            light_db,
        ]
        env = dict(os.environ)
    else:
        mysqldump = _find_mysqldump(mysqldump_path)
        if not mysqldump:
            print("mysqldump introuvable (ni dans le PATH ni dans les installations MySQL par défaut) : "
                  "dump .sql ignoré. Indiquez son chemin avec --mysqldump ou un conteneur avec --mysqldump-docker.")
            return
        cmd = [
            mysqldump,
            f"--host={DB_CONFIG['host']}",
            f"--port={DB_CONFIG['port']}",
            f"--user={DB_CONFIG['user']}",
            "--default-character-set=utf8mb4",
            "--no-tablespaces",
            "--databases",
            light_db,
        ]
        env = dict(os.environ, MYSQL_PWD=DB_CONFIG["password"])
    with open(dump_path, "wb") as fh:
        subprocess.run(cmd, stdout=fh, env=env, check=True)
    print(f"Dump SQL écrit : {dump_path}")


def _parse_id_list(raw: Optional[str], default: Set[int]) -> Set[int]:
    if raw is None:
        return set(default)
    raw = raw.strip()
    if not raw:
        return set()
    return {int(part) for part in raw.split(",") if part.strip()}


def main() -> None:
    parser = argparse.ArgumentParser(description="Export léger de la base M3C (tables exclues, table `value` filtrée).")
    parser.add_argument("--source-db", default=os.getenv("DB_NAME", "m3c_database"), help="Base source (défaut : DB_NAME).")
    parser.add_argument("--light-db", default=None, help="Base allégée cible (défaut : <source>_light).")
    parser.add_argument("--dump", default=None, metavar="FICHIER.sql", help="Dump mysqldump de la base allégée (défaut : <light_db>.sql).")
    parser.add_argument("--no-dump", action="store_true", help="Ne produit pas de dump .sql de la base allégée.")
    parser.add_argument("--mysqldump", default=None, metavar="CHEMIN", help="Chemin de l'exécutable mysqldump (défaut : PATH, puis installations MySQL par défaut sur Windows).")
    parser.add_argument("--mysqldump-docker", default=None, metavar="CONTENEUR", help="Nom du conteneur MySQL : mysqldump est exécuté via docker exec (ex. llmagents-mysql).")
    parser.add_argument("--force", action="store_true", help="Réécrase la base allégée si elle existe déjà.")
    parser.add_argument(
        "--keep-all-tables", action="store_true",
        help="Copie toutes les tables, y compris la liste d'exclusion par défaut.",
    )
    parser.add_argument(
        "--exclude-tables", default=None, metavar="t1,t2",
        help="Tables supplémentaires à ignorer (en plus de la liste par défaut).",
    )
    parser.add_argument(
        "--exclude-property-ids", default=None, metavar="185,999",
        help="property_id à exclure de `value` (défaut : 185 ; chaîne vide pour tout garder).",
    )
    parser.add_argument(
        "--keep-document-content", action="store_true",
        help="Conserve la colonne `content` (texte intégral) de `text_documents` dans la copie.",
    )
    args = parser.parse_args()

    excluded_tables = set() if args.keep_all_tables else set(DEFAULT_EXCLUDED_TABLES)
    if args.exclude_tables:
        excluded_tables |= {t.strip() for t in args.exclude_tables.split(",") if t.strip()}
    excluded_property_ids = _parse_id_list(args.exclude_property_ids, DEFAULT_EXCLUDED_PROPERTY_IDS)
    rag_drop_columns = set() if args.keep_document_content else set(DEFAULT_RAG_DROP_COLUMNS)

    light_db = args.light_db or f"{args.source_db}_light"
    dump_path = None if args.no_dump else (args.dump or f"{light_db}.sql")
    asyncio.run(
        export_lightweight(
            args.source_db,
            light_db,
            excluded_tables=excluded_tables,
            excluded_property_ids=excluded_property_ids,
            force=args.force,
            dump_path=dump_path,
            rag_drop_columns=rag_drop_columns,
            mysqldump_path=args.mysqldump,
            mysqldump_docker=args.mysqldump_docker,
        )
    )


if __name__ == "__main__":
    main()
