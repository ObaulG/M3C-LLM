import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from chunking_strategies import (
    CHARACTER_METHOD,
    build_strategy_filter_qdrant,
    build_strategy_name,
    content_collection_name,
    resolve_strategy_ids,
    strategy_label,
)


class TestBuildStrategyName(unittest.TestCase):
    def test_character_method_matches_historical_format(self):
        # format historique : "recursive_char_<chunk_size>_overlap_<overlap>"
        self.assertEqual(
            build_strategy_name(2700, 400),
            "recursive_char_2700_overlap_400",
        )

    def test_character_method_explicit(self):
        self.assertEqual(
            build_strategy_name(1000, 200, method=CHARACTER_METHOD),
            "recursive_char_1000_overlap_200",
        )

    def test_other_method_uses_method_prefix(self):
        self.assertEqual(
            build_strategy_name(512, 64, method="tokens"),
            "tokens_512_overlap_64",
        )


class TestContentCollectionName(unittest.TestCase):
    def test_format(self):
        self.assertEqual(
            content_collection_name("mistral-embed", 1024),
            "LD-mistral-embed-1024",
        )


class TestStrategyLabel(unittest.TestCase):
    def test_none(self):
        self.assertEqual(strategy_label(None), "stratégie inconnue")

    def test_full_row(self):
        label = strategy_label({
            "id": 1,
            "name": "recursive_char_2700_overlap_400",
            "method": "character",
            "chunk_size": 2700,
            "overlap": 400,
        })
        self.assertEqual(
            label,
            "recursive_char_2700_overlap_400 (character, chunk_size=2700, overlap=400)",
        )

    def test_name_only(self):
        self.assertEqual(strategy_label({"id": 3, "name": "custom"}), "custom")


class TestResolveStrategyIds(unittest.TestCase):
    def test_none(self):
        self.assertIsNone(resolve_strategy_ids(None, None))
        self.assertIsNone(resolve_strategy_ids(None, []))

    def test_single_id(self):
        self.assertEqual(resolve_strategy_ids(3, None), [3])

    def test_multiple_ids_deduplicated_order_kept(self):
        self.assertEqual(resolve_strategy_ids(None, [5, 2, 5, 7]), [5, 2, 7])

    def test_single_element_list(self):
        self.assertEqual(resolve_strategy_ids(None, [4]), [4])

    def test_both_provided_raises(self):
        with self.assertRaises(ValueError):
            resolve_strategy_ids(1, [2, 3])


class TestBuildStrategyFilterQdrant(unittest.TestCase):
    def setUp(self):
        try:
            import qdrant_client  # noqa: F401
        except ImportError:
            self.skipTest("qdrant_client non installé dans cet environnement")

    def test_none_or_empty_returns_none(self):
        self.assertIsNone(build_strategy_filter_qdrant(None))
        self.assertIsNone(build_strategy_filter_qdrant([]))

    def test_single_id_uses_match_value(self):
        from qdrant_client import models
        f = build_strategy_filter_qdrant([7])
        self.assertIsInstance(f, models.Filter)
        self.assertEqual(len(f.must), 1)
        cond = f.must[0]
        self.assertEqual(cond.key, "strategy_id")
        self.assertIsInstance(cond.match, models.MatchValue)
        self.assertEqual(cond.match.value, 7)

    def test_multiple_ids_use_match_any(self):
        from qdrant_client import models
        f = build_strategy_filter_qdrant([1, 2, 3])
        cond = f.must[0]
        self.assertEqual(cond.key, "strategy_id")
        self.assertIsInstance(cond.match, models.MatchAny)
        self.assertEqual(list(cond.match.any), [1, 2, 3])


class TestIndexingModelsAcceptStrategyId(unittest.TestCase):
    """Les requêtes d'indexation acceptent un chunking_strategy_id optionnel
    pour réutiliser une stratégie de chunking existante telle quelle."""

    def test_index_documents_request_accepts_strategy_id(self):
        from indexing.models import IndexDocumentsRequest
        r = IndexDocumentsRequest(
            indexation_type="pdf-from-m3c",
            chunk_size=1500,
            chunk_overlap=200,
            chunking_strategy_id=3,
        )
        self.assertEqual(r.chunking_strategy_id, 3)
        self.assertEqual(r.chunk_size, 1500)

    def test_index_documents_request_strategy_id_defaults_to_none(self):
        from indexing.models import IndexDocumentsRequest
        r = IndexDocumentsRequest(indexation_type="all-with-text")
        self.assertIsNone(r.chunking_strategy_id)

    def test_index_job_request_accepts_strategy_id(self):
        from indexing.models import IndexJobRequest
        r = IndexJobRequest(chunking_strategy_id=7)
        self.assertEqual(r.chunking_strategy_id, 7)


if __name__ == "__main__":
    unittest.main()
