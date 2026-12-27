import importlib.util
import os
import sys
import unittest


APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, APP_DIR)

from profile.services import ensure_user_profile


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


if __name__ == "__main__":
    unittest.main()
