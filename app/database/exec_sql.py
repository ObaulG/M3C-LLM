import os
import sys
import asyncio
from pathlib import Path

import aiomysql

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "3306")),
    "db": os.getenv("DB_NAME", "m3c_database"),
    "user": os.getenv("DB_USER", "OBL"),
    "password": os.getenv("DB_PASSWORD", "azerty"),
    "autocommit": True,
    "charset": "utf8mb4"
}

async def run_sql_file(filename: str) -> None:
    sql_script = Path(filename).read_text(encoding="utf-8")

    conn = await aiomysql.connect(**DB_CONFIG)

    try:
        print("Connecté à MySQL")

        async with conn.cursor() as cursor:
            await cursor.execute(sql_script)

            # Consomme les éventuels résultats des instructions suivantes.
            while await cursor.nextset():
                pass

        await conn.commit()
        print("Script SQL exécuté avec succès !")

    except Exception:
        await conn.rollback()
        raise

    finally:
        conn.close()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sql_filename = sys.argv[1]
    else:
        sql_filename = "sql_tables_scripts/create_question_sessions.sql"
    try:
        asyncio.run(run_sql_file(sql_filename))
    except Exception as error:
        print(f"Erreur : {error}")