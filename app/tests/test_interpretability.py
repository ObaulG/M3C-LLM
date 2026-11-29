import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from knowledge.interpretability import (
    DISPLAY_STATE_LABELS,
    DisplayState,
    build_explanation,
    compute_status,
    compute_uncertainty,
    declared_status_to_score,
    derive_display_state,
    detect_conflict,
    evidence_detail,
    get_rules,
)


class TestComputeStatus(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(compute_status(1.0), "demonstrated")
        self.assertEqual(compute_status(0.8), "demonstrated")
        self.assertEqual(compute_status(0.79), "developing")
        self.assertEqual(compute_status(0.5), "developing")
        self.assertEqual(compute_status(0.49), "encountered")
        self.assertEqual(compute_status(0.0), "encountered")

    def test_clamping(self):
        self.assertEqual(compute_status(12.0), "demonstrated")
        self.assertEqual(compute_status(-3.0), "encountered")


class TestDeclaredScore(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(declared_status_to_score("unknown"), 0.0)
        self.assertEqual(declared_status_to_score("encountered"), 0.3)
        self.assertEqual(declared_status_to_score("developing"), 0.6)
        self.assertEqual(declared_status_to_score("demonstrated"), 0.9)
        self.assertEqual(declared_status_to_score("inconnu"), 0.0)


class TestUncertainty(unittest.TestCase):
    def test_none_without_evaluations(self):
        self.assertIsNone(compute_uncertainty(None))
        self.assertIsNone(compute_uncertainty([]))

    def test_none_single_judge(self):
        self.assertIsNone(compute_uncertainty([{"score": 8, "model": "m1"}]))

    def test_stdev_multiple_judges(self):
        self.assertEqual(compute_uncertainty([{"score": 10}, {"score": 0}]), 0.5)
        self.assertEqual(compute_uncertainty([{"score": 8}, {"score": 8}]), 0.0)

    def test_ignores_invalid_entries(self):
        self.assertIsNone(compute_uncertainty([{"score": "x"}, {"model": "m"}]))


class TestDetectConflict(unittest.TestCase):
    def test_declared_high_eval_low(self):
        self.assertTrue(detect_conflict("demonstrated", 0.2))
        self.assertTrue(detect_conflict("demonstrated", 0.0))
        # écart d'un seul niveau (developing vs encountered) : pas de conflit
        self.assertFalse(detect_conflict("developing", 0.0))

    def test_declared_low_eval_high(self):
        self.assertTrue(detect_conflict("unknown", 0.9))
        self.assertTrue(detect_conflict("encountered", 1.0))

    def test_no_conflict_when_close(self):
        self.assertFalse(detect_conflict("demonstrated", 0.8))
        self.assertFalse(detect_conflict("developing", 0.6))
        self.assertFalse(detect_conflict("encountered", 0.4))

    def test_no_evaluation_no_conflict(self):
        self.assertFalse(detect_conflict("demonstrated", None))
        self.assertFalse(detect_conflict("nimportequoi", 0.9))


class TestDeriveDisplayState(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(derive_display_state("unknown"), DisplayState.NOT_ENCOUNTERED)
        self.assertEqual(derive_display_state("encountered"), DisplayState.EXPOSED)
        self.assertEqual(derive_display_state("developing"), DisplayState.EXPOSED_REPEATED)
        self.assertEqual(derive_display_state("demonstrated"), DisplayState.FAMILIAR)

    def test_conflict_overrides(self):
        self.assertEqual(
            derive_display_state("demonstrated", has_conflict=True),
            DisplayState.TO_CLARIFY,
        )

    def test_appropriated(self):
        self.assertEqual(
            derive_display_state(
                "demonstrated", n_concordant_evaluations=2, days_since_last_interaction=3
            ),
            DisplayState.APPROPRIATED,
        )
        self.assertEqual(
            derive_display_state(
                "demonstrated", n_concordant_evaluations=2, days_since_last_interaction=90
            ),
            DisplayState.FAMILIAR,
        )
        self.assertEqual(
            derive_display_state(
                "demonstrated", n_concordant_evaluations=1, days_since_last_interaction=3
            ),
            DisplayState.FAMILIAR,
        )


class TestBuildExplanation(unittest.TestCase):
    def test_empty_evidence(self):
        text = build_explanation(DisplayState.NOT_ENCOUNTERED, "la résistance corse", [])
        self.assertIn("Non rencontré", text)
        self.assertIn("aucune observation", text)
        self.assertIn("la résistance corse", text)

    def test_with_evidence(self):
        evidences = [
            {"family": "behavioral", "timestamp": datetime(2025, 10, 3), "detail": "consultation"},
            {"family": "behavioral", "timestamp": datetime(2025, 10, 17), "detail": "consultation"},
            {"family": "evaluative", "timestamp": datetime(2025, 10, 17), "detail": "réponse jugée correcte (8/10)"},
        ]
        text = build_explanation(DisplayState.FAMILIAR, "la résistance corse", evidences)
        self.assertIn("Familiarisé", text)
        self.assertIn("2 exposition(s) : 03/10/2025, 17/10/2025", text)
        self.assertIn("réponse jugée correcte (8/10)", text)

    def test_conflict_note(self):
        evidences = [
            {"family": "evaluative", "timestamp": datetime(2025, 10, 17), "detail": "note 2/10"},
            {"family": "declarative", "timestamp": datetime(2025, 10, 20), "detail": "statut déclaré « demonstrated »"},
        ]
        text = build_explanation(DisplayState.TO_CLARIFY, "k", evidences)
        self.assertIn("À clarifier", text)
        self.assertIn("divergent", text)
        self.assertIn("déclaration du visiteur du 20/10/2025", text)


class TestEvidenceDetail(unittest.TestCase):
    def test_evaluative(self):
        detail = evidence_detail(
            "evaluative", "knowledge_item_evaluation",
            {"score": 8, "mastery_score": 0.8, "knowledge_status": "demonstrated"},
        )
        self.assertIn("note 8/10", detail)
        self.assertIn("maîtrise 80%", detail)
        self.assertIn("demonstrated", detail)

    def test_declarative(self):
        self.assertEqual(
            evidence_detail("declarative", "knowledge_declaration", {"declared_status": "developing"}),
            "statut déclaré « developing »",
        )
        self.assertEqual(
            evidence_detail("declarative", "language", {"event": "language"}),
            "language",
        )

    def test_behavioral_and_empty(self):
        self.assertEqual(evidence_detail("behavioral", "resource_view", None), "resource_view")
        self.assertEqual(evidence_detail("evaluative", "x", {}), "x")


class TestRules(unittest.TestCase):
    def test_rules_structure(self):
        rules = get_rules()
        for key in ("chain", "status_thresholds", "declared_scores", "display_states", "auditability"):
            self.assertIn(key, rules)
        self.assertEqual(rules["chain"]["evidence_sources"], ["declarative", "behavioral", "evaluative"])
        self.assertIn(DisplayState.TO_CLARIFY.value, rules["display_states"])
        self.assertEqual(DISPLAY_STATE_LABELS[DisplayState.TO_CLARIFY.value], "À clarifier")
        self.assertEqual(rules["status_thresholds"], {"demonstrated": 0.8, "developing": 0.5})


if __name__ == "__main__":
    unittest.main()
