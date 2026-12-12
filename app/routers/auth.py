"""Router FastAPI pour l'authentification.

Regroupe les routes /api/auth/* (inscription, connexion, utilisateur
courant, dconnexion). Ces routes taient auparavant dfinies dans
api_server.py.
"""
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Cookie, HTTPException, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import auth
from database.database import get_db_connection

router = APIRouter(prefix="/api/auth", tags=["Auth"])

AUTH_COOKIE_NAME = "m3c_api_key"


class AuthRegisterRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=255)
    email: str = Field(...)
    password: str = Field(..., min_length=6)
    gender: Optional[str] = None
    age_range: Optional[str] = None
    academic_status: Optional[str] = None
    search_goals: Optional[List[str]] = None
    request_moderator_role: bool = Field(
        default=False,
        description="Demander le rôle moderator (accès aux pages de gestion de contenu)",
    )
    role_request_message: Optional[str] = Field(
        default=None,
        max_length=2000,
        description="Message facultatif motivant la demande de rôle",
    )


class AuthLoginRequest(BaseModel):
    username: str = Field(...)
    password: str = Field(...)


class MistralApiKeyRequest(BaseModel):
    mistral_api_key: Optional[str] = Field(default=None, max_length=255)


class ProfileInfoRequest(BaseModel):
    gender: Optional[str] = None
    age_range: Optional[str] = None
    academic_status: Optional[str] = None
    search_goals: Optional[List[str]] = None


class AuthUserResponse(BaseModel):
    user_id: int
    username: str
    email: str
    role: str
    is_active: bool
    created_at: Optional[str] = None
    gender: Optional[str] = None
    age_range: Optional[str] = None
    academic_status: Optional[str] = None
    search_goals: List[str] = []


class AuthResponse(BaseModel):
    user: AuthUserResponse


def _set_auth_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        AUTH_COOKIE_NAME,
        token,
        max_age=auth._TOKEN_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )


def _clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(AUTH_COOKIE_NAME, path="/")


@router.post("/register", response_model=AuthResponse)
async def register(request: AuthRegisterRequest):
    """Cre un nouveau compte utilisateur dans la table `users`."""
    try:
        user, token = await auth.create_user(
            username=request.username,
            email=request.email,
            password=request.password,
            gender=request.gender,
            age_range=request.age_range,
            academic_status=request.academic_status,
            search_goals=request.search_goals,
        )
        if request.request_moderator_role:
            message = (request.role_request_message or "").strip() or None
            async with await get_db_connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO user_role_change (user_id, requested_role, message, status)
                        VALUES (%s, 'moderator', %s, 'pending')
                        """,
                        (user["user_id"], message),
                    )
                    await conn.commit()
        response = JSONResponse(content=AuthResponse(user=AuthUserResponse(**user)).model_dump(mode="json"))
        _set_auth_cookie(response, token)
        return response
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        print(f"[{datetime.now().isoformat()}] ERREUR inscription: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Erreur lors de la cration du compte.")


@router.post("/login", response_model=AuthResponse)
async def login(request: AuthLoginRequest):
    """Connecte un utilisateur existant  partir de son nom d'utilisateur ou email."""
    try:
        user, token = await auth.authenticate_user(request.username, request.password)
        response = JSONResponse(content=AuthResponse(user=AuthUserResponse(**user)).model_dump(mode="json"))
        _set_auth_cookie(response, token)
        return response
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))
    except Exception as e:
        print(f"[{datetime.now().isoformat()}] ERREUR connexion: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Erreur lors de la connexion.")


@router.get("/me")
async def get_current_user(
    m3c_api_key: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = None,
):
    """Retourne l'utilisateur associ au cookie de session (ou Bearer token)."""
    user_id = auth.user_id_from_token(m3c_api_key)
    if user_id is None:
        user_id = auth.user_id_from_authorization(authorization)
    if user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Non authentifi.")
    user = await auth.get_user_by_id(user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Utilisateur introuvable.")
    return {"user": AuthUserResponse(**user)}


@router.get("/me/mistral-api-key")
async def get_my_mistral_api_key(
    m3c_api_key: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = None,
):
    """Retourne l'état de la clé API Mistral enregistrée pour l'utilisateur connecté.

    Ne renvoie jamais la clé elle-même, seulement un masque et un booléen.
    """
    user_id = auth.user_id_from_token(m3c_api_key)
    if user_id is None:
        user_id = auth.user_id_from_authorization(authorization)
    if user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Non authentifié.")
    stored = await auth.get_user_mistral_api_key(user_id)
    from mistral_api_key_manager import user_mistral_api_key_required
    return {
        "has_api_key": bool(stored),
        "masked": (stored[:4] + "…" + stored[-4:]) if stored and len(stored) > 8 else None,
        "required": user_mistral_api_key_required(),
    }


@router.put("/me/mistral-api-key")
async def set_my_mistral_api_key(
    request: MistralApiKeyRequest,
    m3c_api_key: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = None,
):
    """Enregistre (ou efface, si null/vide) la clé API Mistral de l'utilisateur connecté."""
    user_id = auth.user_id_from_token(m3c_api_key)
    if user_id is None:
        user_id = auth.user_id_from_authorization(authorization)
    if user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Non authentifié.")
    api_key = (request.mistral_api_key or "").strip() or None
    if api_key is not None:
        from mistral_api_key_manager import verify_mistral_api_key
        if not verify_mistral_api_key(api_key):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Clé API Mistral invalide. Vérifiez que vous avez copié la bonne clé.",
            )
    await auth.set_user_mistral_api_key(user_id, api_key)
    return {"has_api_key": bool(api_key)}


@router.put("/me/profile-info")
async def update_my_profile_info(
    request: ProfileInfoRequest,
    m3c_api_key: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = None,
):
    """Met à jour les informations de profil de l'utilisateur connecté."""
    user_id = auth.user_id_from_token(m3c_api_key)
    if user_id is None:
        user_id = auth.user_id_from_authorization(authorization)
    if user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Non authentifié.")
    try:
        return await auth.update_user_profile_info(
            user_id,
            gender=request.gender,
            age_range=request.age_range,
            academic_status=request.academic_status,
            search_goals=request.search_goals,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/logout")
async def logout(
    response: Response,
    m3c_api_key: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = None,
):
    """Rvoque le token de session (cookie ou Bearer) et efface le cookie."""
    token = m3c_api_key or auth._token_from_authorization(authorization)
    if token:
        auth.revoke_token("Bearer " + token)
    _clear_auth_cookie(response)
    return {"message": "Dconnect."}
