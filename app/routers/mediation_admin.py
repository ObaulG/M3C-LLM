"""Router d'agrégation institutionnelle de la médiation (vue pseudonymisée).

Le modèle utilisateur agrégé sert d'instrument d'évaluation des actions de
médiation : quels thèmes sont effectivement rencontrés, lesquels restent
inexplorés, à quel point les expositions se transforment en familiarités.
Aucune donnée nominative : uniquement des agrégats par thème.

Route :
- GET /api/admin/mediation/overview  (rôle admin requis)
"""
from typing import List, Optional

from fastapi import APIRouter, Cookie, HTTPException, Query, status
from pydantic import BaseModel, Field
import aiomysql

from database.database import get_db_connection

router = APIRouter(prefix="/api/admin/mediation", tags=["Mediation Admin"])


class ThemeMediationStats(BaseModel):
    theme_id: int = Field(..., description="Identifiant du thème")
    theme_name: str = Field(..., description="Nom du thème")
    users_exposed: int = Field(..., description="Visiteurs distincts ayant une observation ciblant ce thème")
    knowledge_exposed: int = Field(..., description="Connaissances du thème rencontrées (état différent de unknown)")
    familiarised: int = Field(..., description="Connaissances familiarisées (developing / demonstrated)")
    appropriated: int = Field(..., description="Connaissances démontrées (demonstrated)")
    conversion_rate: Optional[float] = Field(None, description="familiarisées / rencontrées (exposition -> familiarité)")
    unexplored: bool = Field(..., description="Aucune observation sur ce thème")


class MediationOverview(BaseModel):
    total_users: int = Field(..., description="Visiteurs distincts observés")
    total_observations: int = Field(..., description="Nombre total d'observations")
    themes_explored: int = Field(..., description="Thèmes effectivement rencontrés")
    themes_unexplored: int = Field(..., description="Thèmes restant inexplorés")
    themes: List[ThemeMediationStats] = Field(..., description="Agrégats par thème (pseudonymisés)")


@router.get(
    "/overview",
    response_model=MediationOverview,
    summary="Vue agrégée et pseudonymisée de la médiation, par thème",
)
async def mediation_overview(
    limit: int = Query(500, ge=1, le=2000),
    m3c_api_key: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = None,
):
    """
    Instrument d'évaluation des actions de médiation pour l'institution :
    thèmes rencontrés vs inexplorés, taux de conversion exposition -> familiarité.
    """
    import auth as auth_module

    uid = auth_module.user_id_from_token(m3c_api_key)
    if uid is None:
        uid = auth_module.user_id_from_authorization(authorization)
    if uid is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Non autorisé")
    user = await auth_module.get_user_by_id(uid)
    if not user or user.get("role") not in auth_module.ADMIN_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Rôle admin requis")

    async with await get_db_connection() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT COUNT(DISTINCT user_id) AS n FROM observations")
            total_users = (await cur.fetchone())["n"] or 0
            await cur.execute("SELECT COUNT(*) AS n FROM observations")
            total_observations = (await cur.fetchone())["n"] or 0
            await cur.execute(
                """
                SELECT t.id AS theme_id, t.name AS theme_name,
                       (SELECT COUNT(DISTINCT o.user_id) FROM observation_targets ot
                         JOIN observations o ON o.id = ot.observation_id
                         WHERE ot.target_type = 'theme' AND ot.target_id = CONCAT(t.id, '')) AS users_exposed,
                       (SELECT COUNT(DISTINCT uks.knowledge_id) FROM user_knowledge_states uks
                         JOIN knowledge_item_themes kit ON kit.knowledge_id = uks.knowledge_id
                         WHERE kit.theme_id = t.id AND uks.status <> 'unknown') AS knowledge_exposed,
                       (SELECT COUNT(DISTINCT uks.knowledge_id) FROM user_knowledge_states uks
                         JOIN knowledge_item_themes kit ON kit.knowledge_id = uks.knowledge_id
                         WHERE kit.theme_id = t.id AND uks.status IN ('developing', 'demonstrated')) AS familiarised,
                       (SELECT COUNT(DISTINCT uks.knowledge_id) FROM user_knowledge_states uks
                         JOIN knowledge_item_themes kit ON kit.knowledge_id = uks.knowledge_id
                         WHERE kit.theme_id = t.id AND uks.status = 'demonstrated') AS appropriated
                FROM themes t
                ORDER BY users_exposed DESC, t.name
                LIMIT %s
                """,
                (limit,),
            )
            rows = await cur.fetchall()

    themes: List[ThemeMediationStats] = []
    for r in rows:
        users_exposed = r["users_exposed"] or 0
        knowledge_exposed = r["knowledge_exposed"] or 0
        familiarised = r["familiarised"] or 0
        themes.append(ThemeMediationStats(
            theme_id=r["theme_id"],
            theme_name=r["theme_name"],
            users_exposed=users_exposed,
            knowledge_exposed=knowledge_exposed,
            familiarised=familiarised,
            appropriated=r["appropriated"] or 0,
            conversion_rate=round(familiarised / knowledge_exposed, 4) if knowledge_exposed else None,
            unexplored=(users_exposed == 0 and knowledge_exposed == 0),
        ))

    explored = sum(1 for t in themes if not t.unexplored)
    return MediationOverview(
        total_users=total_users,
        total_observations=total_observations,
        themes_explored=explored,
        themes_unexplored=len(themes) - explored,
        themes=themes,
    )
