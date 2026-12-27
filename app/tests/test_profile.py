import importlib.util
import os
import sys
import unittest


APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, APP_DIR)

from profile.services import (
    ensure_user_profile,
    get_knowledge_by_theme,
    get_profile_stats,
    get_recent_observations,
    get_theme_stats,
)


SPEC = importlib.util.spec_from_file_location(
    "postgres_profile_test",
    os.path.join(APP_DIR, "database", "postgres.py"),
)
postgres = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(postgres)


class FakeConnection:
    def __init__(self):
        self.queries = []

    async def fetch(self, query, *params):
        self.queries.append((query, params))
        return []


class FakePool:
    async def release(self, connection):
        pass


class TestEnsureUserProfile(unittest.IsolatedAsyncioTestCase):
    async def test_is_active_is_a_typed_parameter(self):
        raw_connection = FakeConnection()
        connection = postgres._PooledPgConnection(raw_connection, FakePool())

        await ensure_user_profile("7", connection)

        query, params = raw_connection.queries[0]
        normalized = " ".join(query.split())
        self.assertEqual(params, ("7", True))
        self.assertIn(
            "VALUES ($1, $2, CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING RETURNING *",
            normalized,
        )
        self.assertNotIn(" TRUE", normalized)


class TestProfileQueries(unittest.IsolatedAsyncioTestCase):
    async def test_queries_are_converted_for_postgres(self):
        raw_connection = FakeConnection()
        connection = postgres._PooledPgConnection(raw_connection, FakePool())

        await get_profile_stats("7", connection)
        await get_theme_stats("7", connection)
        await get_knowledge_by_theme("7", connection)
        await get_recent_observations("7", connection)

        queries = [" ".join(query.split()) for query, _ in raw_connection.queries]
        stats_query = next(query for query in queries if "total_observations" in query)
        self.assertIn("CONCAT(uks.knowledge_id, '') = ot_knowledge.target_id", stats_query)

        theme_query = next(query for query in queries if "theme_name" in query and "HAVING" in query)
        self.assertIn("ot2.target_id = CONCAT(t.id, '')", theme_query)
        self.assertIn("ot.target_id = CONCAT(t.id, '')", theme_query)
        self.assertIn("HAVING COUNT(DISTINCT o.id) > 0 OR COALESCE(uit.weight, 0) > 0", theme_query)

        knowledge_query = next(query for query in queries if "entities_json" in query)
        self.assertIn("jsonb_agg(", knowledge_query)
        self.assertIn("jsonb_build_object(", knowledge_query)
        self.assertNotIn("JSON_ARRAYAGG", knowledge_query)
        self.assertNotIn("JSON_OBJECT", knowledge_query)

        observations_query = next(query for query in queries if "targets_str" in query)
        self.assertIn("STRING_AGG(", observations_query)
        self.assertNotIn("SEPARATOR", observations_query)


if __name__ == "__main__":
    unittest.main()
