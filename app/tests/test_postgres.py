import importlib.util
import os
import unittest


MODULE_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "postgres.py")
SPEC = importlib.util.spec_from_file_location("postgres_under_test", MODULE_PATH)
postgres = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(postgres)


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
    def __init__(self, rows=None):
        self.rows = rows or []
        self.queries = []

    async def fetch(self, query, *params):
        self.queries.append((query, params))
        return self.rows


class TestQueryConversion(unittest.TestCase):
    def test_user_table_is_quoted(self):
        cases = (
            ("SELECT id FROM user WHERE id = %s", 'FROM "user" WHERE id = $1'),
            ("INSERT INTO user (name) VALUES (%s)", 'INTO "user" (name) VALUES ($1)'),
            ("UPDATE user SET role = %s WHERE id = %s", 'UPDATE "user" SET role = $1 WHERE id = $2'),
            ("SELECT * FROM `user`", 'SELECT * FROM "user"'),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertIn(expected, postgres.convert_query(query))

    def test_user_join_does_not_quote_similar_table_names(self):
        query = "SELECT * FROM user_role_change urc JOIN user u ON u.id = urc.user_id"
        converted = postgres.convert_query(query)
        self.assertIn("FROM user_role_change urc", converted)
        self.assertIn('JOIN "user" u', converted)

    def test_profile_upsert_uses_user_id(self):
        query = """
            INSERT INTO user_profile_info (user_id, gender, age_range, academic_status, search_goals)
            VALUES (%s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                gender = VALUES(gender),
                age_range = VALUES(age_range),
                academic_status = VALUES(academic_status),
                search_goals = VALUES(search_goals);
        """
        converted = postgres.convert_query(query)
        self.assertIn('ON CONFLICT ("user_id") DO UPDATE SET', converted)
        self.assertIn('gender = EXCLUDED."gender"', converted)
        self.assertIn('search_goals = EXCLUDED."search_goals"', converted)
        self.assertNotIn("VALUES(gender)", converted)

    def test_composite_upsert_preserves_expressions(self):
        query = """
            INSERT INTO user_knowledge_states (user_id, knowledge_id, score)
            VALUES (%s, %s, %s)
            ON DUPLICATE KEY UPDATE score = GREATEST(score, VALUES(score));
        """
        converted = postgres.convert_query(query)
        self.assertIn('ON CONFLICT ("user_id", "knowledge_id") DO UPDATE SET', converted)
        self.assertIn('GREATEST(score, EXCLUDED."score")', converted)

    def test_group_concat_supports_nested_expressions(self):
        query = """
            SELECT GROUP_CONCAT(
                CONCAT(ot.target_type, ':', ot.target_id, ':', ot.weight)
                SEPARATOR ','
            )
            FROM observation_targets ot
        """
        converted = postgres.convert_query(query)
        self.assertIn(
            "STRING_AGG(CONCAT(ot.target_type, ':', ot.target_id, ':', ot.weight), ',')",
            converted,
        )
        self.assertNotIn("SEPARATOR", converted)
        self.assertNotIn("GROUP_CONCAT", converted)

    def test_group_concat_uses_mysql_default_separator(self):
        converted = postgres.convert_query(
            "SELECT GROUP_CONCAT(DISTINCT tc.document_id) FROM text_chunks tc"
        )
        self.assertIn("STRING_AGG(DISTINCT CONCAT(tc.document_id, ''), ',')", converted)

    def test_target_id_comparisons_are_converted_to_text(self):
        cases = (
            (
                "SELECT * FROM user_knowledge_states uks JOIN observation_targets ot ON uks.knowledge_id = ot.target_id",
                "CONCAT(uks.knowledge_id, '') = ot.target_id",
            ),
            (
                "SELECT * FROM themes t JOIN observation_targets ot ON ot.target_id = t.id",
                "ot.target_id = CONCAT(t.id, '')",
            ),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertIn(expected, postgres.convert_query(query))

    def test_having_aliases_are_replaced_only_in_having_clause(self):
        query = """
            SELECT COUNT(DISTINCT o.id) AS observation_count,
                   COALESCE(uit.weight, 0) AS interest_weight
            FROM observations o
            HAVING observation_count > 0 OR interest_weight > 0
            ORDER BY interest_weight DESC
        """
        converted = postgres.convert_query(query)
        self.assertIn("HAVING COUNT(DISTINCT o.id) > 0 OR COALESCE(uit.weight, 0) > 0", converted)
        self.assertIn("ORDER BY interest_weight DESC", converted)

    def test_smallint_boolean_literals_are_converted_outside_strings(self):
        query = "SELECT * FROM answers WHERE is_correct = TRUE AND is_raw = FALSE AND note = 'TRUE'"
        converted = postgres.convert_query(query)
        self.assertIn("is_correct = 1", converted)
        self.assertIn("is_raw = 0", converted)
        self.assertIn("note = 'TRUE'", converted)

    def test_double_quoted_mysql_strings_are_converted(self):
        converted = postgres.convert_query(
            'SELECT * FROM `user` WHERE `name` = "alice" AND `role` = "guest"'
        )
        self.assertIn('FROM "user"', converted)
        self.assertIn('"name" = \'alice\'', converted)
        self.assertIn('"role" = \'guest\'', converted)

    def test_json_functions_are_converted(self):
        query = """
            SELECT JSON_ARRAYAGG(JSON_OBJECT('id', ki.id, 'name', ki.name)),
                   JSON_ARRAY('a', 'b')
            FROM knowledge_items ki
        """
        converted = postgres.convert_query(query)
        self.assertIn("json_agg(json_build_object('id', ki.id, 'name', ki.name))", converted)
        self.assertIn("json_build_array('a', 'b')", converted)
        self.assertNotIn("JSON_ARRAYAGG", converted)
        self.assertNotIn("JSON_OBJECT", converted)


class TestCursor(unittest.IsolatedAsyncioTestCase):
    async def test_default_cursor_returns_tuples_and_dict_cursor_returns_dicts(self):
        connection = FakeConnection([Record(id=7, name="alice")])
        pooled = postgres._PooledPgConnection(connection, None)

        cursor = pooled.cursor()
        await cursor.execute("SELECT id, name FROM user")
        self.assertEqual(await cursor.fetchone(), (7, "alice"))

        dict_cursor = pooled.cursor(postgres.DictCursor)
        await dict_cursor.execute("SELECT id, name FROM user")
        self.assertEqual(await dict_cursor.fetchone(), {"id": 7, "name": "alice"})

    async def test_insert_returning_sets_lastrowid(self):
        connection = FakeConnection([Record(id=42, name="alice")])
        cursor = postgres._PgCursor(connection)

        await cursor.execute("INSERT INTO user (name) VALUES (%s);", ("alice",))

        query = connection.queries[0][0]
        self.assertIn('INSERT INTO "user"', query)
        self.assertTrue(query.endswith("RETURNING *;"))
        self.assertEqual(cursor.lastrowid, 42)

    async def test_conflicting_insert_does_not_reuse_an_old_id(self):
        connection = FakeConnection([Record(id=42, name="alice")])
        cursor = postgres._PgCursor(connection)
        await cursor.execute("INSERT INTO user (name) VALUES (%s)", ("alice",))
        self.assertEqual(cursor.lastrowid, 42)

        connection.rows = []
        await cursor.execute(
            "INSERT INTO user (name) VALUES (%s) ON CONFLICT DO NOTHING",
            ("alice",),
        )
        self.assertIsNone(cursor.lastrowid)

    async def test_custom_integer_primary_key_sets_lastrowid(self):
        connection = FakeConnection([Record(feedback_id=9, message_id="message")])
        cursor = postgres._PgCursor(connection)

        await cursor.execute(
            "INSERT INTO chatbot_feedbacks (message_id) VALUES (%s)",
            ("message",),
        )

        self.assertEqual(cursor.lastrowid, 9)


if __name__ == "__main__":
    unittest.main()
