"""Règles d'interprétation du modèle utilisateur : lisibilité constitutive.

Ce module centralise les règles documentées qui font de l'interprétabilité
une propriété constitutive du modèle M_u(t) : aucune variable latente,
chaque état affiché est reconstituable depuis les observations horodatées
qui le fondent (fonction de lisibilité I : M_u(t) -> R).

Chaîne d'interprétation (Bodily, Kay et al., LAK 2018) :
  ontologie -> sources de preuve -> raisonnement -> représentation
  k = (id_k, p_k, E_k, T_k, S_k)
  -> observations déclaratives / comportementales / évaluatives
  -> compute_status / detect_conflict / derive_display_state
  -> page de profil + preuve affichée (build_explanation)
"""
from datetime import datetime
from enum import Enum
from statistics import pstdev
from typing import Any, Dict, List, Optional

# Seuils documentés de dérivation du statut depuis un score de maîtrise (0-1).
SCORE_THRESHOLDS = {"demonstrated": 0.8, "developing": 0.5}

STATUS_ORDER = {"unknown": 0, "encountered": 1, "developing": 2, "demonstrated": 3}

# Score (0-1) associé à chaque statut déclaré par le visiteur.
DECLARED_SCORES = {"unknown": 0.0, "encountered": 0.3, "developing": 0.6, "demonstrated": 0.9}

# Paramètres de l'état dérivé « approprié ».
RECENCY_DAYS = 30
CONCORDANT_EVALUATIONS_FOR_APPROPRIATION = 2


class DisplayState(str, Enum):
    """Échelle ordinale affichée (états dérivés, jamais stockés en base)."""

    NOT_ENCOUNTERED = "non_rencontre"
    EXPOSED = "expose"
    EXPOSED_REPEATED = "expose_a_plusieurs_reprises"
    FAMILIAR = "familiarise"
    APPROPRIATED = "approprie"
    TO_CLARIFY = "a_clarifier"


DISPLAY_STATE_LABELS = {
    DisplayState.NOT_ENCOUNTERED.value: "Non rencontré",
    DisplayState.EXPOSED.value: "Exposé",
    DisplayState.EXPOSED_REPEATED.value: "Exposé à plusieurs reprises",
    DisplayState.FAMILIAR.value: "Familiarisé",
    DisplayState.APPROPRIATED.value: "Approprié",
    DisplayState.TO_CLARIFY.value: "À clarifier",
}


def compute_status(mastery_score: float) -> str:
    """Statut dérivé d'un score de maîtrise (0-1) : règle documentée, pas un seuil appris."""
    score = max(0.0, min(1.0, float(mastery_score)))
    if score >= SCORE_THRESHOLDS["demonstrated"]:
        return "demonstrated"
    if score >= SCORE_THRESHOLDS["developing"]:
        return "developing"
    return "encountered"


def declared_status_to_score(declared_status: str) -> float:
    """Score (0-1) associé à un statut déclaré par le visiteur."""
    return DECLARED_SCORES.get(declared_status, 0.0)


def compute_uncertainty(individual_evaluations: Optional[List[Dict[str, Any]]]) -> Optional[float]:
    """Incertitude (0-1) associée au score du juge LLM : dispersion des notes des évaluateurs.

    Retourne None si moins de deux évaluations individuelles (juge unique :
    incertitude non estimée, le score ne doit pas être affiché comme valeur nue).
    """
    if not individual_evaluations:
        return None
    scores: List[float] = []
    for ev in individual_evaluations:
        try:
            scores.append(max(0.0, min(10.0, float(ev.get("score", 0)))) / 10.0)
        except (TypeError, ValueError, AttributeError):
            continue
    if len(scores) < 2:
        return None
    return round(pstdev(scores), 2)


def detect_conflict(declared_status: str, evaluative_score: Optional[float]) -> bool:
    """Détecte une contradiction entre déclaration du visiteur et observation évaluative.

    Un écart d'au moins deux niveaux sur l'échelle ordinale des statuts
    (ex. « demonstrated » déclaré mais score évaluatif < 0.5) produit un
    état dérivé « à clarifier » plutôt qu'un choix arbitraire entre sources.
    """
    if evaluative_score is None or declared_status not in STATUS_ORDER:
        return False
    evaluative_status = compute_status(float(evaluative_score))
    return abs(STATUS_ORDER[declared_status] - STATUS_ORDER[evaluative_status]) >= 2


def derive_display_state(
    status: str,
    *,
    has_conflict: bool = False,
    n_concordant_evaluations: int = 0,
    days_since_last_interaction: Optional[float] = None,
) -> DisplayState:
    """État affiché dérivé de l'état stocké : échelle ordinale à 5 niveaux + « à clarifier »."""
    if has_conflict:
        return DisplayState.TO_CLARIFY
    if status == "demonstrated":
        recent = days_since_last_interaction is None or days_since_last_interaction <= RECENCY_DAYS
        if recent and n_concordant_evaluations >= CONCORDANT_EVALUATIONS_FOR_APPROPRIATION:
            return DisplayState.APPROPRIATED
        return DisplayState.FAMILIAR
    if status == "developing":
        return DisplayState.EXPOSED_REPEATED
    if status == "encountered":
        return DisplayState.EXPOSED
    return DisplayState.NOT_ENCOUNTERED


def evidence_detail(family: str, specific_type: str, payload: Optional[Dict[str, Any]]) -> str:
    """Détail lisible d'une preuve, construit à partir de son payload structuré."""
    payload = payload or {}
    if family == "evaluative":
        parts: List[str] = []
        if payload.get("score") is not None:
            parts.append(f"note {payload.get('score')}/10")
        mastery = payload.get("mastery_score")
        if mastery is not None:
            try:
                parts.append(f"maîtrise {round(float(mastery) * 100)}%")
            except (TypeError, ValueError):
                pass
        if payload.get("knowledge_status"):
            parts.append(f"statut {payload.get('knowledge_status')}")
        return ", ".join(parts) if parts else specific_type
    if family == "declarative":
        declared = payload.get("declared_status")
        if declared:
            return f"statut déclaré « {declared} »"
        return str(payload.get("event", specific_type))
    return specific_type


def _format_date(ts: Any) -> str:
    if isinstance(ts, datetime):
        return ts.strftime("%d/%m/%Y")
    return str(ts)


def build_explanation(display_state: Any, knowledge_label: Optional[str], evidences: List[Dict[str, Any]]) -> str:
    """Fonction de lisibilité I : M_u(t) -> R.

    Reconstitue la représentation lisible d'un état à partir des seules
    observations qui la fondent, ex. : « Familiarisé avec la résistance
    corse : 2 exposition(s) : 03/10/2025, 17/10/2025 ; évaluation du
    17/10/2025 (réponse jugée correcte) ».

    Chaque evidence est un dict {family: 'declarative'|'behavioral'|'evaluative',
    timestamp, detail}.
    """
    state_value = display_state.value if isinstance(display_state, DisplayState) else display_state
    label = DISPLAY_STATE_LABELS.get(state_value, str(state_value))
    target = f"« {knowledge_label} »" if knowledge_label else "cette connaissance"
    if not evidences:
        return f"{label} avec {target} : aucune observation enregistrée à ce jour."

    parts: List[str] = []
    exposures = [e for e in evidences if e.get("family") == "behavioral"]
    evaluations = [e for e in evidences if e.get("family") == "evaluative"]
    declarations = [e for e in evidences if e.get("family") == "declarative"]

    if exposures:
        dates = ", ".join(_format_date(e.get("timestamp")) for e in exposures)
        parts.append(f"{len(exposures)} exposition(s) : {dates}")
    if evaluations:
        evals = "; ".join(
            f"évaluation du {_format_date(e.get('timestamp'))} ({e.get('detail', '—')})"
            for e in evaluations
        )
        parts.append(evals)
    if declarations:
        last = declarations[-1]
        parts.append(
            f"déclaration du visiteur du {_format_date(last.get('timestamp'))} ({last.get('detail', '—')})"
        )
    if state_value == DisplayState.TO_CLARIFY.value:
        parts.append("les sources déclaratives et évaluatives divergent")

    return f"{label} avec {target} : " + " ; ".join(parts) + "."


def get_rules() -> Dict[str, Any]:
    """Chaîne d'interprétation documentée et inspectable (servie par GET /api/interpretability/rules)."""
    return {
        "property": (
            "interpretability is constitutive: no latent variables; every displayed state "
            "is rebuilt from timestamped, traceable observations (I: M_u(t) -> R)"
        ),
        "chain": {
            "ontology": "k = (id_k, p_k, E_k, T_k, S_k) — app/database/sql_tables_scripts/modele-utilisateur-connaissances-observations.md",
            "evidence_sources": ["declarative", "behavioral", "evaluative"],
            "reasoning": "app/knowledge/interpretability.py",
            "representation": "profile page + build_explanation (preuve affichée avec l'état)",
        },
        "status_thresholds": SCORE_THRESHOLDS,
        "declared_scores": DECLARED_SCORES,
        "display_states": {s.value: DISPLAY_STATE_LABELS[s.value] for s in DisplayState},
        "display_state_derivation": {
            "has_conflict": DisplayState.TO_CLARIFY.value,
            "unknown": DisplayState.NOT_ENCOUNTERED.value,
            "encountered": DisplayState.EXPOSED.value,
            "developing": DisplayState.EXPOSED_REPEATED.value,
            "demonstrated": (
                f"{DisplayState.FAMILIAR.value} (ou {DisplayState.APPROPRIATED.value} si récence <= "
                f"{RECENCY_DAYS} j et >= {CONCORDANT_EVALUATIONS_FOR_APPROPRIATION} évaluations concordantes)"
            ),
        },
        "conflict_rule": "detect_conflict : écart >= 2 niveaux entre statut déclaré et statut évaluatif",
        "uncertainty_rule": "compute_uncertainty : écart-type des notes des juges LLM (None si juge unique)",
        "auditability": "model_evidences + user_model_history (trigger_observation_id)",
    }
