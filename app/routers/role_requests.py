"""Router FastAPI pour les demandes de changement de rôle.

Gère la table `user_role_change` (script
database/sql_tables_scripts/create_user_role_change.sql) : les utilisateurs
peuvent demander le rôle "moderator" — qui donne accès aux pages de gestion
de contenu (questions, éléments de connaissance, indexation...) — depuis
l'inscription ou depuis leur page de profil. Un message facultatif peut
accompagner la demande. Seuls les global_admin (créés manuellement en base)
peuvent consulter, approuver ou refuser les demandes ; l'approbation attribue
le rôle demandé à l'utilisateur.

Routes :
- POST /api/role-requests                      (créer une demande)
- GET  /api/role-requests/me                   (ses propres demandes)
- GET  /api/role-requests                      (toutes les demandes, global_admin)
- POST /api/role-requests/{id}/approve         (approuver, global_admin)
- POST /api/role-requests/{id}/reject          (refuser, global_admin)
"""
from datetime import datetime
from typing import List, Optional

import aiomysql

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

import auth
from database.database import get_db_connection
from dependencies import require_global_admin

router = APIRouter(prefix="/api/role-requests", tags=["Role Requests"])

# Rôles qu'un utilisateur peut demander via ce router. Les global_admin sont
# créés manuellement en base et ne passent jamais par une demande.
REQUESTABLE_ROLES = ("moderator",)


class RoleRequestCreate(BaseModel):
    """Demande de changement de rôle déposée par un utilisateur."""
    requested_role: str = Field("moderator", description="Rôle demandé")
    message: Optional[str] = Field(
        None,
        max_length=2000,
        description="Message facultatif motivant la demande",
    )


class RoleRequestDecision(BaseModel):
    """Décision d'un global_admin sur une demande."""
    admin_response: Optional[str] = Field(
        None,
        max_length=2000,
        description="Réponse facultative adressée à l'utilisateur",
    )


class RoleRequestResponse(BaseModel):
    """Une demande de changement de rôle."""
    id: int
    user_id: int
    username: Optional[str] = None
    email: Optional[str] = None
    current_role: Optional[str] = None
    requested_role: str
    message: Optional[str] = None
    status: str
    admin_response: Optional[str] = None
    created: Optional[str] = None
    handled: Optional[str] = None
    handled_by: Optional[int] = None


class RoleRequestListResponse(BaseModel):
    requests: List[RoleRequestResponse]
    count: int


async def _current_user(request: Request) -> dict:
    """Récupère l'utilisateur connecté (cookie de session ou Bearer token)."""
    user_id = auth.user_id_from_token(request.cookies.get("m3c_api_key"))
    if user_id is None:
        user_id = auth.user_id_from_authorization(request.headers.get("authorization"))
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
    return user


def _row_to_response(row: dict) -> RoleRequestResponse:
    return RoleRequestResponse(
        id=row["id"],
        user_id=row["user_id"],
        username=row.get("username"),
        email=row.get("email"),
        current_role=row.get("current_role"),
        requested_role=row["requested_role"],
        message=row.get("message"),
        status=row["status"],
        admin_response=row.get("admin_response"),
        created=str(row["created"]) if row.get("created") else None,
        handled=str(row["handled"]) if row.get("handled") else None,
        handled_by=row.get("handled_by"),
    )


_LIST_REQUESTS_JOIN = """
    SELECT urc.id, urc.user_id, urc.requested_role, urc.message, urc.status,
           urc.admin_response, urc.created, urc.handled, urc.handled_by,
           u.name AS username, u.email, u.role AS current_role
    FROM user_role_change urc
    JOIN user u ON u.id = urc.user_id
"""


@router.post("", response_model=RoleRequestResponse, status_code=status.HTTP_201_CREATED)
async def create_role_request(
    request: RoleRequestCreate,
    user: dict = Depends(_current_user),
):
    """
    Dépose une demande de changement de rôle (moderator) pour l'utilisateur
    connecté. Refusée si le rôle n'est pas demandable, si l'utilisateur
    possède déjà un rôle d'administration, ou si une demande identique est
    déjà en attente.
    """
    requested_role = (request.requested_role or "").strip().lower()
    if requested_role not in REQUESTABLE_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Rôle non demandable : {requested_role}. "
                   f"Rôles demandables : {', '.join(REQUESTABLE_ROLES)}.",
        )
    current_role = (user.get("role") or "").strip().lower()
    if current_role in auth.ADMIN_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Votre compte a déjà le rôle '{user.get('role')}', "
                   "aucune demande n'est nécessaire.",
        )

    message = (request.message or "").strip() or None

    async with await get_db_connection() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id FROM user_role_change "
                "WHERE user_id = %s AND requested_role = %s AND status = 'pending'",
                (user["user_id"], requested_role),
            )
            if await cur.fetchone():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Vous avez déjà une demande en attente pour ce rôle.",
                )
            await cur.execute(
                """
                INSERT INTO user_role_change (user_id, requested_role, message, status)
                VALUES (%s, %s, %s, 'pending')
                """,
                (user["user_id"], requested_role, message),
            )
            request_id = cur.lastrowid
            await conn.commit()
            await cur.execute(
                _LIST_REQUESTS_JOIN + " WHERE urc.id = %s",
                (request_id,),
            )
            row = await cur.fetchone()

    return _row_to_response(row)


@router.get("/me", response_model=RoleRequestListResponse)
async def list_my_role_requests(user: dict = Depends(_current_user)):
    """Liste les demandes de changement de rôle de l'utilisateur connecté."""
    async with await get_db_connection() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                _LIST_REQUESTS_JOIN + " WHERE urc.user_id = %s ORDER BY urc.created DESC",
                (user["user_id"],),
            )
            rows = await cur.fetchall()

    return RoleRequestListResponse(
        requests=[_row_to_response(row) for row in rows],
        count=len(rows),
    )


@router.get("", response_model=RoleRequestListResponse)
async def list_role_requests(
    admin: dict = Depends(require_global_admin),
    status_filter: Optional[str] = None,
):
    """Liste toutes les demandes de changement de rôle (global_admin uniquement)."""
    if status_filter and status_filter not in ("pending", "approved", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Statut invalide : pending, approved ou rejected.",
        )

    async with await get_db_connection() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            if status_filter:
                await cur.execute(
                    _LIST_REQUESTS_JOIN + " WHERE urc.status = %s ORDER BY urc.created DESC",
                    (status_filter,),
                )
            else:
                await cur.execute(_LIST_REQUESTS_JOIN + " ORDER BY urc.created DESC")
            rows = await cur.fetchall()

    return RoleRequestListResponse(
        requests=[_row_to_response(row) for row in rows],
        count=len(rows),
    )


async def _get_pending_request(cur, request_id: int) -> dict:
    await cur.execute(
        _LIST_REQUESTS_JOIN + " WHERE urc.id = %s",
        (request_id,),
    )
    row = await cur.fetchone()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Demande introuvable.",
        )
    return row


@router.post("/{request_id}/approve", response_model=RoleRequestResponse)
async def approve_role_request(
    request_id: int,
    admin: dict = Depends(require_global_admin),
):
    """
    Approuve une demande en attente : attribue le rôle demandé à
    l'utilisateur et clôt la demande (global_admin uniquement).
    """
    async with await get_db_connection() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            row = await _get_pending_request(cur, request_id)
            if row["status"] != "pending":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Demande déjà traitée (statut : {row['status']}).",
                )
            await cur.execute(
                "UPDATE user SET role = %s WHERE id = %s",
                (row["requested_role"], row["user_id"]),
            )
            await cur.execute(
                """
                UPDATE user_role_change
                SET status = 'approved', handled = NOW(), handled_by = %s
                WHERE id = %s
                """,
                (admin["user_id"], request_id),
            )
            await conn.commit()
            row = await _get_pending_request(cur, request_id)

    print(
        f"[{datetime.now().isoformat()}] Demande de rôle #{request_id} approuvée : "
        f"utilisateur #{row['user_id']} → '{row['requested_role']}' "
        f"(par global_admin #{admin['user_id']})."
    )
    return _row_to_response(row)


@router.post("/{request_id}/reject", response_model=RoleRequestResponse)
async def reject_role_request(
    request_id: int,
    decision: RoleRequestDecision,
    admin: dict = Depends(require_global_admin),
):
    """Refuse une demande en attente (global_admin uniquement)."""
    async with await get_db_connection() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            row = await _get_pending_request(cur, request_id)
            if row["status"] != "pending":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Demande déjà traitée (statut : {row['status']}).",
                )
            admin_response = (decision.admin_response or "").strip() or None
            await cur.execute(
                """
                UPDATE user_role_change
                SET status = 'rejected', admin_response = %s,
                    handled = NOW(), handled_by = %s
                WHERE id = %s
                """,
                (admin_response, admin["user_id"], request_id),
            )
            await conn.commit()
            row = await _get_pending_request(cur, request_id)

    return _row_to_response(row)
