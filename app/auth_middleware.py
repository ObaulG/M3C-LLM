"""Middleware d'authentification globale.

Force la connexion pour toutes les fonctionnalités de l'application :
pages du portail (sauf l'index et la page de connexion) et endpoints API
(sauf /api/auth/* et /api/health). Les utilisateurs non connectés sont
redirigés vers la page de connexion (ou 401 pour les appels API).
"""
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import auth

AUTH_COOKIE_NAME = "m3c_api_key"
LOGIN_PAGE_PATH = "/static/auth.html"
INDEX_PAGE_PATH = "/static/index.html"
PUBLIC_HTML_PAGES = ("index.html", "auth.html")

# Pages d'administration et de gestion de contenu : réservées aux rôles
# auth.ADMIN_ROLES (global_admin, moderator).
ADMIN_PAGE_PREFIXES = ("/admin", "/static/admin/")
RESTRICTED_HTML_PAGES = ("questions_management.html",)
PUBLIC_API_PREFIXES = ("/api/auth/",)
# /api/chunking-strategies : métadonnées read-only des stratégies de chunking
# (nom, méthode, tailles, nombre de chunks) — sans contenu de documents —
# nécessaires au sélecteur de stratégie du chatbot et testables sans session.
PUBLIC_API_PATHS = ("/api/health", "/api/chunking-strategies")
PUBLIC_ROOT_PATHS = ("/", "/docs", "/redoc", "/openapi.json", "/favicon.ico")


def _is_admin_page(path: str) -> bool:
    if path.startswith(ADMIN_PAGE_PREFIXES):
        return True
    name = path.rstrip("/").rsplit("/", 1)[-1]
    return name in RESTRICTED_HTML_PAGES


def _is_public_path(path: str) -> bool:
    if path in PUBLIC_ROOT_PATHS:
        return True
    if path in PUBLIC_API_PATHS or path.startswith(PUBLIC_API_PREFIXES):
        return True
    if path.startswith("/admin"):
        return False
    if path.startswith("/static"):
        name = path.rstrip("/").rsplit("/", 1)[-1]
        if not name:
            return True
        if not name.endswith(".html"):
            return True
        return name in PUBLIC_HTML_PAGES
    return False


def _current_user_id(request: Request) -> Optional[int]:
    token = request.cookies.get(AUTH_COOKIE_NAME)
    user_id = auth.user_id_from_token(token)
    if user_id is None:
        user_id = auth.user_id_from_authorization(request.headers.get("authorization"))
    return user_id


def install_auth_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        user_id = _current_user_id(request)
        if not _is_public_path(path) and user_id is None:
            if path.startswith("/api/"):
                return JSONResponse(
                    {"detail": "Authentification requise."},
                    status_code=401,
                )
            return RedirectResponse(LOGIN_PAGE_PATH, status_code=302)
        if user_id is not None and _is_admin_page(path):
            user = await auth.get_user_by_id(user_id)
            role = (user or {}).get("role", "").strip().lower() if user else ""
            if (user or {}).get("is_active") is False or role not in auth.ADMIN_ROLES:
                if path.startswith("/api/"):
                    return JSONResponse(
                        {
                            "detail": (
                                f"Accès réservé aux rôles {', '.join(auth.ADMIN_ROLES)}."
                            )
                        },
                        status_code=403,
                    )
                return HTMLResponse(
                    "<!DOCTYPE html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
                    "<title>Accès refusé</title></head><body style=\"font-family:sans-serif;"
                    "text-align:center;padding:3rem\"><h1>403 — Accès refusé</h1>"
                    "<p>Cette page d'administration est réservée aux rôles "
                    f"{', '.join(auth.ADMIN_ROLES)}.</p>"
                    f"<p><a href=\"{INDEX_PAGE_PATH}\">Retour à l'accueil</a></p>"
                    "</body></html>",
                    status_code=403,
                )
        return await call_next(request)
