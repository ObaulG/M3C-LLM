import importlib.util
import os
import sys
import types
import unittest
from datetime import datetime
from unittest import mock


APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


postgres = load_module("postgres_auth_test", os.path.join(APP_DIR, "database", "postgres.py"))


class Record:
    def __init__(self, **values):
        self.values = values

    def keys(self):
        return self.values.keys()

    def __getitem__(self, key):
        return self.values[key]

    def __iter__(self):
        return iter(self.values.values())


class FakeAuthConnection:
    def __init__(self):
        self.queries = []

    async def fetch(self, query, *params):
        self.queries.append((query, params))
        normalized = " ".join(query.split()).upper()
        if normalized.startswith('INSERT INTO "USER"'):
            return [Record(id=7, name=params[0])]
        if normalized.startswith('SELECT ID, NAME, EMAIL, ROLE, IS_ACTIVE, CREATED FROM "USER"'):
            return [
                Record(
                    id=7,
                    name="alice",
                    email="alice@example.test",
                    role="guest",
                    is_active=1,
                    created=datetime(2026, 1, 1),
                )
            ]
        raise AssertionError(query)


class FakePool:
    async def release(self, connection):
        pass


def load_auth(connection):
    pooled = postgres._PooledPgConnection(connection, FakePool())
    database_package = types.ModuleType("database")
    database_module = types.ModuleType("database.database")
    database_module.DB_CONFIG = {}

    async def get_db_connection():
        return pooled

    database_module.get_db_connection = get_db_connection
    database_package.database = database_module
    modules = {
        "database": database_package,
        "database.database": database_module,
    }
    with mock.patch.dict(sys.modules, modules):
        return load_module("auth_under_test", os.path.join(APP_DIR, "auth.py"))


class TestCreateUser(unittest.IsolatedAsyncioTestCase):
    async def test_is_active_is_a_typed_parameter(self):
        connection = FakeAuthConnection()
        auth = load_auth(connection)

        user, token = await auth.create_user(
            username="alice",
            email="alice@example.test",
            password="secret1",
        )

        self.assertEqual(user["user_id"], 7)
        self.assertTrue(user["is_active"])
        self.assertTrue(token)
        insert_query, params = connection.queries[0]
        normalized = " ".join(insert_query.split())
        self.assertEqual(len(params), 5)
        self.assertIs(params[4], True)
        self.assertIn(
            "VALUES ($1, $2, $3, $4, $5, CURRENT_TIMESTAMP) RETURNING *",
            normalized,
        )
        self.assertNotIn(" TRUE", normalized)


if __name__ == "__main__":
    unittest.main()
