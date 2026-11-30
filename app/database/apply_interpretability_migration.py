"""Applique la migration d'interprétabilité constitutive (idempotent).

Ajoute si elles manquent :
- user_knowledge_states.uncertainty, user_knowledge_states.has_conflict (+ index idx_uks_conflict)
- user_profiles.profile_visible

Sans cette migration, le code renvoie :
    pymysql.err.OperationalError: (1054, "Unknown column 'uks.uncertainty' in 'field list'")

Usage (depuis app/) :
    python3 -m database.apply_interpretability_migration

Équivalent manuel (MySQL >= 8.0.29 ou MariaDB, pour le IF NOT EXISTS) :
    mysql -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" -p "$DB_NAME" \
        < database/sql_tables_scripts/migrate_interpretability.sql

Ou via le conteneur Docker :
    docker exec -i llmagents-mysql mysql -u root -p"$MYSQL_ROOT_PASSWORD" "$DB_NAME" \
        < app/database/sql_tables_scripts/migrate_interpretability.sql
"""
import asyncio
import os
import sys

import aiomysql

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "3306")),
    "db": os.getenv("DB_NAME", "m3c_database"),
    "user": os.getenv("DB_USER", "OBL"),
    "password": os.getenv("DB_PASSWORD", "azerty"),
    "autocommit": True,
    "charset": "utf8mb4",
}

COLUMNS = [
    ("user_knowledge_states", "uncertainty", "DECIMAL(3,2) DEFAULT NULL AFTER confidence"),
    ("user_knowledge_states", "has_conflict", "BOOLEAN NOT NULL DEFAULT FALSE AFTER uncertainty"),
    ("user_profiles", "profile_visible", "BOOLEAN NOT NULL DEFAULT TRUE AFTER is_active"),
]

INDEX_TABLE = "user_knowledge_states"
INDEX_NAME = "idx_uks_conflict"
INDEX_STMT = f"CREATE INDEX {INDEX_NAME} ON {INDEX_TABLE} (user_id, has_conflict)"


async def _column_exists(cur, table: str, column: str) -> bool:
    await cur.execute(
        """
        SELECT COUNT(*) FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s
        """,
        (table, column),
    )
    return (await cur.fetchone())[0] > 0


async def _index_exists(cur, table: str, index: str) -> bool:
    await cur.execute(
        """
        SELECT COUNT(*) FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s
        """,
        (table, index),
    )
    return (await cur.fetchone())[0] > 0


async def apply() -> None:
    conn = await aiomysql.connect(**DB_CONFIG)
    try:
        async with conn.cursor() as cur:
            for table, column, definition in COLUMNS:
                if await _column_exists(cur, table, column):
                    print(f"déjà présent : {table}.{column}")
                    continue
                await cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {definition}")
                print(f"ajouté : {table}.{column}")
            if await _index_exists(cur, INDEX_TABLE, INDEX_NAME):
                print(f"index déjà présent : {INDEX_NAME}")
            else:
                await cur.execute(INDEX_STMT)
                print(f"index créé : {INDEX_NAME}")
        await conn.commit()
        print("Migration d'interprétabilité appliquée.")
    except Exception:
        await conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    asyncio.run(apply())
