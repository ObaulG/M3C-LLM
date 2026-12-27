import os
import sys
import unittest
from unittest import mock


APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, APP_DIR)

import database.database as database
from database import postgres


class Record:
    def __init__(self, **values):
        self.values = values

    def keys(self):
        return self.values.keys()

    def __getitem__(self, key):
        return self.values[key]

    def __iter__(self):
        return iter(self.values.values())


class FakeConnection:
    def __init__(self):
        self.queries = []

    async def fetch(self, query, *params):
        self.queries.append((query, params))
        if query.lstrip().upper().startswith("INSERT INTO OBSERVATIONS"):
            return [Record(id=11)]
        return []


class FakePool:
    async def release(self, connection):
        pass


class TestDatabaseQueries(unittest.IsolatedAsyncioTestCase):
    async def test_question_indexing_query_matches_schema_types(self):
        raw_connection = FakeConnection()
        connection = postgres._PooledPgConnection(raw_connection, FakePool())

        async def get_db_connection():
            return connection

        with mock.patch.object(database, "get_db_connection", new=get_db_connection):
            result = await database.get_all_questions_for_indexing()

        self.assertEqual(result, [])
        query, params = raw_connection.queries[0]
        normalized = " ".join(query.split())
        self.assertEqual(params, ())
        self.assertIn("qa.is_correct = 1", normalized)
        self.assertIn("STRING_AGG(DISTINCT CONCAT(tc.document_id, ''), ',')", normalized)
        self.assertNotIn("GROUP_CONCAT", normalized)
        self.assertNotIn("= TRUE", normalized)

    async def test_document_query_matches_schema_types(self):
        raw_connection = FakeConnection()
        connection = postgres._PooledPgConnection(raw_connection, FakePool())

        result = await database.get_all_documents(connection)

        self.assertEqual(result, [])
        query, params = raw_connection.queries[0]
        normalized = " ".join(query.split())
        self.assertEqual(params, ())
        self.assertIn("td.source_id = CONCAT(m.item_id, '')", normalized)
        self.assertIn("td.source_id = CONCAT(v_title.resource_id, '')", normalized)
        self.assertIn("td.source_id = CONCAT(v_creator.resource_id, '')", normalized)
        self.assertIn("m.extension = 'pdf'", normalized)
        self.assertNotIn('"pdf"', normalized)
        self.assertIn("STRING_AGG(DISTINCT CONCAT(v_creator.value, ''), ', ')", normalized)

    async def test_observation_is_raw_is_converted_by_the_wrapper(self):
        raw_connection = FakeConnection()
        connection = postgres._PooledPgConnection(raw_connection, FakePool())

        observation_id = await database.record_profile_visibility_consent(
            connection,
            "7",
            True,
        )

        self.assertEqual(observation_id, 11)
        query, params = raw_connection.queries[0]
        normalized = " ".join(query.split())
        self.assertEqual(len(params), 2)
        self.assertIn("1.0, 1) RETURNING *", normalized)
        self.assertNotIn(" TRUE", normalized)


if __name__ == "__main__":
    unittest.main()
