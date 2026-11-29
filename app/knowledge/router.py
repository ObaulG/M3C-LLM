"""Router exposant les règles d'interprétabilité du modèle utilisateur."""
from fastapi import APIRouter

from knowledge.interpretability import get_rules

router = APIRouter(prefix="/api/interpretability", tags=["Interpretability"])


@router.get("/rules", summary="Règles documentées de dérivation des états affichés")
async def get_interpretability_rules():
    """
    Retourne la chaîne d'interprétation documentée (ontologie -> preuves ->
    raisonnement -> représentation), les seuils, l'échelle d'états affichés
    et les règles de conflit / incertitude.
    """
    return get_rules()
