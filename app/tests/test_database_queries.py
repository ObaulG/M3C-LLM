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
        self.rows = []

    async def fetch(self, query, *params):
        self.queries.append((query, params))
        if query.lstrip().upper().startswith("INSERT INTO OBSERVATIONS"):
            return [Record(id=11)]
        return self.rows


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

    async def test_cursor_converts_id_params_to_schema_types(self):
        raw_connection = FakeConnection()
        raw_connection.rows = [Record(id=45)]
        connection = postgres._PooledPgConnection(raw_connection, FakePool())

        cursor = await connection.cursor()
        self.assertIsInstance(cursor, postgres._PgCursor)

        result = await database.get_document_id_from_resource_id(connection, 123)
        self.assertEqual(result, (45,))
        query, params = raw_connection.queries[0]
        self.assertEqual(params, ("123",))
        self.assertIn("source_id = $1", query)

        raw_connection.rows = [Record(source_id="resource-123")]
        resource_id = await database.get_resource_id_from_document_id(connection, 45)
        self.assertEqual(resource_id, "resource-123")
        _, params = raw_connection.queries[1]
        self.assertEqual(params, (45,))

        await cursor.execute("SELECT id FROM text_chunks WHERE id = %s", ("0001",))
        _, params = raw_connection.queries[2]
        self.assertEqual(params, ("0001",))

        await cursor.execute(
            "SELECT td.source_id FROM text_documents td WHERE td.id = %s",
            ("116806",),
        )
        _, params = raw_connection.queries[3]
        self.assertEqual(params, (116806,))

    async def test_rag_numeric_id_params_are_integers(self):
        raw_connection = FakeConnection()
        raw_connection.rows = [Record(source_id="116806")]
        connection = postgres._PooledPgConnection(raw_connection, FakePool())

        resource_id = await database.get_resource_id_from_document_id(connection, "116806")
        self.assertEqual(resource_id, "116806")

        raw_connection.rows = [Record(title="Title", creator="Creator", created_at=None)]
        metadata = await database.get_resource_basic_metadata(connection, resource_id)

        self.assertEqual(metadata["title"], "Title")
        self.assertEqual(raw_connection.queries[0][1], (116806,))
        self.assertEqual(raw_connection.queries[1][1], (116806,))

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

    async def test_get_all_text_chunks_binds_filters_as_typed_comparisons(self):
        raw_connection = FakeConnection()
        connection = postgres._PooledPgConnection(raw_connection, FakePool())

        await database.get_all_text_chunks(connection, 45)
        query, params = raw_connection.queries[0]
        normalized = " ".join(query.split())
        self.assertEqual(params, (45,))
        self.assertIn("WHERE tc.document_id = $1", normalized)
        self.assertNotIn("IS NULL OR", normalized)
        self.assertNotIn("`", query)

        await database.get_all_text_chunks(connection, 45, 2)
        query, params = raw_connection.queries[1]
        normalized = " ".join(query.split())
        self.assertEqual(params, (45, 2))
        self.assertIn("WHERE tc.document_id = $1 AND tc.strategy_id = $2", normalized)
        self.assertNotIn("IS NULL OR", normalized)

        await database.get_all_text_chunks(connection, None)
        query, params = raw_connection.queries[2]
        normalized = " ".join(query.split())
        self.assertEqual(params, ())
        self.assertNotIn(" WHERE ", normalized)
        self.assertIn("ORDER BY tc.document_id ASC, tc.num_page ASC, tc.position_in_page ASC", normalized)


if __name__ == "__main__":
    unittest.main()
