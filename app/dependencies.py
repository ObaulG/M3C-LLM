"""Dépendances FastAPI partagées.

Fournissent aux endpoints les instances applicatives (pipeline RAG,
évaluateurs) stockées sur ``app.state`` par le lifespan, à la place de
variables globales de module.
"""
from typing import Annotated, Optional

from fastapi import Depends, HTTPException, Request, status

import auth
from rag_pipeline import RAGPipeline


def get_rag_pipeline(request: Request) -> RAGPipeline:
    """Retourne le pipeline RAG initialisé, ou 503 s'il ne l'est pas encore."""
    pipeline = getattr(request.app.state, "rag_pipeline", None)
    if pipeline is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Le système RAG n'est pas encore initialisé. Veuillez réessayer dans quelques instants.",
        )
    return pipeline


RagPipelineDep = Annotated[RAGPipeline, Depends(get_rag_pipeline)]


def _user_id_from_request(request: Request) -> Optional[int]:
    user_id = auth.user_id_from_token(request.cookies.get("m3c_api_key"))
    if user_id is None:
        user_id = auth.user_id_from_authorization(request.headers.get("authorization"))
    return user_id


async def require_admin_role(request: Request) -> dict:
    """Dépendance FastAPI : limite l'accès aux rôles d'administration (ADMIN_ROLES)."""
    user_id = _user_id_from_request(request)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentification requise.",
        )
    user = await auth.get_user_by_id(user_id)
    if not user or not user.get("is_active"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Utilisateur introuvable ou inactif.",
        )
    role = (user.get("role") or "").strip().lower()
    if role not in auth.ADMIN_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Accès réservé aux rôles {', '.join(auth.ADMIN_ROLES)}. "
                f"Utilisateur #{user.get('user_id')} connecté avec le rôle '{user.get('role')}'."
            ),
        )
    return user


AdminUserDep = Annotated[dict, Depends(require_admin_role)]


async def require_global_admin(request: Request) -> dict:
    """Dépendance FastAPI : limite l'accès au rôle global_admin uniquement.

    Utilisé pour le traitement des demandes de changement de rôle
    (table user_role_change) : seul un global_admin peut approuver ou refuser
    l'attribution du rôle moderator.
    """
    user = await require_admin_role(request)
    if (user.get("role") or "").strip().lower() != "global_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès réservé au rôle global_admin.",
        )
    return user


GlobalAdminUserDep = Annotated[dict, Depends(require_global_admin)]
