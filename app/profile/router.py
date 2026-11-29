"""
Router FastAPI pour la page de profil utilisateur.

Ce router expose les endpoints pour :
- Afficher la page de profil (GET /profile)
- Récupérer les données du profil en JSON (GET /api/profile/{user_id})
- Exporter le profil en CSV (GET /api/profile/{user_id}/export/csv)
"""
from fastapi import APIRouter, Request, HTTPException, Query, status, Depends, Cookie
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from typing import Optional
from pydantic import BaseModel, Field
import io

from .page_builder import build_profile_page, build_profile_page_with_auth, generate_profile_csv
from .services import (
    get_user_profile_data,
    get_knowledge_state_why,
    is_profile_visible,
    user_exists,
    ensure_user_profile,
    _get_profile_db_connection as get_db_connection,
)
from .models import UserProfileResponse
from database.database import record_profile_visibility_consent


# Créer le router avec le préfixe /profile
router = APIRouter(prefix="/profile", tags=["Profile"])


class ConsentRequest(BaseModel):
    visible: bool = Field(..., description="Consentement du visiteur à la visibilité de son profil")


def _resolve_requester(m3c_api_key: Optional[str], authorization: Optional[str]) -> Optional[str]:
    import auth as auth_module
    uid = auth_module.user_id_from_token(m3c_api_key)
    if uid is None:
        uid = auth_module.user_id_from_authorization(authorization)
    return str(uid) if uid is not None else None


async def _is_admin(requester_id: str) -> bool:
    try:
        import auth as auth_module
        user = await auth_module.get_user_by_id(int(requester_id))
    except (TypeError, ValueError):
        return False
    return bool(user) and user.get("role") in ("admin", "global_admin")


async def _check_profile_access(user_id: str, requester_id: Optional[str], conn) -> None:
    """Le propriétaire et les admins voient toujours le profil ; sinon respecter le consentement."""
    if requester_id is not None and requester_id == user_id:
        return
    if requester_id is not None and await _is_admin(requester_id):
        return
    if not await is_profile_visible(user_id, conn):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Ce profil n'est pas visible (consentement retiré par le visiteur).",
        )


async def _profile_access_guard(request: Request) -> None:
    """Appliqué à toutes les routes /profile/api/{user_id}/* : 403 si profil non visible."""
    user_id = request.path_params.get("user_id")
    if user_id is None:
        return
    requester_id = _resolve_requester(
        request.cookies.get("m3c_api_key"),
        request.headers.get("authorization"),
    )
    async with await get_db_connection() as conn:
        if not await user_exists(user_id, conn):
            return
        await _check_profile_access(user_id, requester_id, conn)


router.dependencies.append(Depends(_profile_access_guard))


# ============================================================================
# Endpoint pour afficher la page de profil
# ============================================================================

@router.get(
    "/",
    response_class=HTMLResponse,
    summary="Page de profil utilisateur",
    description="Affiche la page de profil avec les statistiques de visite, ressources consultées, thèmes et éléments de connaissance.",
)
async def get_profile_page(request: Request):
    """
    Retourne la page de profil utilisateur rendue avec Jinja2.
    
    Le user_id est récupéré depuis l'authentification (session, state ou headers).
    """
    return await build_profile_page_with_auth(request)


# ============================================================================
# Endpoints API pour récupérer les données du profil
# ============================================================================

@router.get(
    "/api/me",
    response_model=UserProfileResponse,
    summary="Récupère les données du profil de l'utilisateur connecté",
    description="Retourne les données du profil de l'utilisateur actuellement authentifié "
                "(identifié via le cookie de session m3c_api_key).",
)
async def get_current_user_profile(
    m3c_api_key: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = None,
    view: str = Query("visitor", pattern="^(visitor|researcher)$"),
):
    """
    Récupère les données du profil de l'utilisateur actuellement authentifié.
    
    Défini avant "/api/{user_id}" pour ne pas être capturé par ce chemin
    dynamique. L'utilisateur est identifié via le cookie httpOnly posé par
    /api/auth/login, ou via un header Authorization Bearer.
    """
    import auth as auth_module
    
    user_id = auth_module.user_id_from_token(m3c_api_key)
    if user_id is None:
        user_id = auth_module.user_id_from_authorization(authorization)
    
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Non autorisé - Veuillez vous connecter"
        )
    
    user_id = str(user_id)
    
    async with await get_db_connection() as conn:
        await ensure_user_profile(user_id, conn)
        profile_data = await get_user_profile_data(user_id, conn, view=view)
    
    return profile_data

@router.get(
    "/api/{user_id}",
    response_model=UserProfileResponse,
    summary="Récupère les données du profil",
    description="Retourne toutes les données du profil utilisateur au format JSON.",
)
async def get_profile_data(
    user_id: str,
    view: str = Query("visitor", pattern="^(visitor|researcher)$"),
):
    """
    Récupère toutes les données du profil pour un utilisateur spécifique.

    Args:
        user_id: Identifiant de l'utilisateur
        view: visitor (états affichés + preuves, sans score) ou researcher (données brutes)

    Returns:
        UserProfileResponse: Toutes les données du profil

    Raises:
        HTTPException: Si l'utilisateur n'existe pas ou si le profil n'est pas visible
    """
    async with await get_db_connection() as conn:
        exists = await user_exists(user_id, conn)
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Utilisateur {user_id} introuvable"
            )

        profile_data = await get_user_profile_data(user_id, conn, view=view)

    return profile_data


@router.get(
    "/api/{user_id}/stats",
    summary="Récupère les statistiques du profil",
    description="Retourne uniquement les statistiques globales du profil utilisateur.",
)
async def get_profile_stats(user_id: str):
    """
    Récupère les statistiques globales pour un utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        
    Returns:
        JSON avec les statistiques du profil
    """
    from .services import get_profile_stats
    
    async with await get_db_connection() as conn:
        exists = await user_exists(user_id, conn)
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Utilisateur {user_id} introuvable"
            )
        
        stats = await get_profile_stats(user_id, conn)
    
    return JSONResponse(content=stats.model_dump())


@router.get(
    "/api/{user_id}/resources",
    summary="Récupère les ressources consultées",
    description="Retourne la liste des ressources consultées par l'utilisateur.",
)
async def get_profile_resources(user_id: str, limit: int = 100):
    """
    Récupère les ressources consultées par un utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        limit: Nombre maximum de ressources à retourner
        
    Returns:
        JSON avec la liste des ressources
    """
    from .services import get_visited_resources
    
    async with await get_db_connection() as conn:
        exists = await user_exists(user_id, conn)
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Utilisateur {user_id} introuvable"
            )
        
        resources = await get_visited_resources(user_id, conn, limit)
    
    return JSONResponse(content={
        "user_id": user_id,
        "resources": [r.model_dump() for r in resources],
        "count": len(resources)
    })


@router.get(
    "/api/{user_id}/themes",
    summary="Récupère les statistiques par thème",
    description="Retourne les statistiques pour chaque thème exploré par l'utilisateur.",
)
async def get_profile_themes(user_id: str, limit: int = 50):
    """
    Récupère les statistiques par thème pour un utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        limit: Nombre maximum de thèmes à retourner
        
    Returns:
        JSON avec la liste des statistiques par thème
    """
    from .services import get_theme_stats
    
    async with await get_db_connection() as conn:
        exists = await user_exists(user_id, conn)
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Utilisateur {user_id} introuvable"
            )
        
        themes = await get_theme_stats(user_id, conn, limit)
    
    return JSONResponse(content={
        "user_id": user_id,
        "themes": [t.model_dump() for t in themes],
        "count": len(themes)
    })


@router.get(
    "/api/{user_id}/knowledge",
    summary="Récupère les éléments de connaissance",
    description="Retourne les éléments de connaissance groupés par thème pour l'utilisateur.",
)
async def get_profile_knowledge(user_id: str, limit_per_theme: int = 20):
    """
    Récupère les éléments de connaissance groupés par thème pour un utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        limit_per_theme: Nombre maximum de connaissances par thème
        
    Returns:
        JSON avec les connaissances groupées par thème
    """
    from .services import get_knowledge_by_theme
    
    async with await get_db_connection() as conn:
        exists = await user_exists(user_id, conn)
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Utilisateur {user_id} introuvable"
            )
        
        knowledge_by_theme = await get_knowledge_by_theme(user_id, conn, limit_per_theme)
    
    # Convertir le dictionnaire en une structure serializable
    result = {}
    for theme_name, theme_group in knowledge_by_theme.items():
        result[theme_name] = {
            "theme_id": theme_group.theme_id,
            "theme_name": theme_group.theme_name,
            "knowledge_items": [ki.model_dump() for ki in theme_group.knowledge_items]
        }
    
    return JSONResponse(content={
        "user_id": user_id,
        "knowledge_by_theme": result,
        "theme_count": len(result)
    })


# ============================================================================
# Endpoint pour exporter le profil en CSV
# ============================================================================

@router.get(
    "/api/{user_id}/observations",
    summary="Récupère l'état des observations",
    description="Retourne le nombre d'observations par famille (déclarative, comportementale, évaluative) "
                "et les observations les plus récentes, conformément au modèle "
                "modele-utilisateur-connaissances-observations.md.",
)
async def get_profile_observations(user_id: str, limit: int = 50):
    """
    Récupère l'état des observations pour un utilisateur.

    Args:
        user_id: Identifiant de l'utilisateur
        limit: Nombre maximum d'observations récentes à retourner

    Returns:
        JSON avec les statistiques par type d'observation et l'historique récent
    """
    from .services import get_observation_type_stats, get_recent_observations

    async with await get_db_connection() as conn:
        exists = await user_exists(user_id, conn)
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Utilisateur {user_id} introuvable"
            )

        type_stats = await get_observation_type_stats(user_id, conn)
        recent_observations = await get_recent_observations(user_id, conn, limit)

    return JSONResponse(content={
        "user_id": user_id,
        "type_stats": [t.model_dump(mode="json") for t in type_stats],
        "recent_observations": [o.model_dump(mode="json") for o in recent_observations],
        "count": len(recent_observations),
    })


@router.get(
    "/api/{user_id}/export/csv",
    summary="Exporte le profil en CSV",
    description="Génère et télécharge un fichier CSV avec toutes les données du profil.",
)
async def export_profile_csv(user_id: str):
    """
    Exporte les données du profil utilisateur au format CSV.
    
    Args:
        user_id: Identifiant de l'utilisateur
        
    Returns:
        StreamingResponse avec le fichier CSV
    """
    async with await get_db_connection() as conn:
        exists = await user_exists(user_id, conn)
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Utilisateur {user_id} introuvable"
            )
    
    # Générer le CSV
    csv_content = await generate_profile_csv(user_id)
    
    # Créer une réponse de streaming
    csv_bytes = io.BytesIO(csv_content.encode('utf-8-sig'))
    
    from datetime import datetime
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        iter([csv_bytes.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=profile_{user_id}_{timestamp}.csv"
        }
    )


# ============================================================================
# Auditabilité : pourquoi cet état ? (fonction de lisibilité I : M_u(t) -> R)
# ============================================================================

@router.get(
    "/api/{user_id}/knowledge/{knowledge_id}/why",
    summary="Reconstitue l'état d'une connaissance depuis ses preuves",
    description="Retourne l'état stocké, l'état affiché dérivé, la preuve affichée, "
                "la liste des observations qui fondent l'état et l'historique des changements.",
)
async def get_knowledge_why(user_id: str, knowledge_id: int):
    async with await get_db_connection() as conn:
        exists = await user_exists(user_id, conn)
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Utilisateur {user_id} introuvable"
            )
        why = await get_knowledge_state_why(user_id, knowledge_id, conn)
    if why is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Aucun état de connaissance pour knowledge_id={knowledge_id}"
        )
    return why


# ============================================================================
# Consentement à la visibilité du profil (garde-fou éthique)
# ============================================================================

@router.post(
    "/api/me/consent",
    summary="Consentement du visiteur à la visibilité de son profil",
    description="Enregistre le consentement comme observation déclarative traçable "
                "et met à jour user_profiles.profile_visible.",
)
async def set_profile_consent(
    request: ConsentRequest,
    m3c_api_key: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = None,
):
    user_id = _resolve_requester(m3c_api_key, authorization)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Non autorisé - Veuillez vous connecter"
        )
    async with await get_db_connection() as conn:
        await ensure_user_profile(user_id, conn)
        observation_id = await record_profile_visibility_consent(conn, user_id, request.visible)
    return {
        "user_id": user_id,
        "profile_visible": request.visible,
        "observation_id": observation_id,
    }



