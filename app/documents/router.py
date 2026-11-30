"""
Router FastAPI pour la consultation des documents et de leurs chunks.

Regroupe les routes permettant de :
- lister tous les documents disponibles avec leurs metadonnees (get_document_list),
- lister les chunks d'un document donne avec leur contenu (get_document_chunks),
- fournir les valeurs (table `value`) d'un resource pour sa page d'affichage
  (get_resource_values_page).

Ces routes etaient auparavant eclatees entre api_server.py (liste des documents)
et knowledge_items/router.py (chunks d'un document). Elles sont desormais exposees
sous un prefixe commun /api/documents pour servir les pages HTML de l'interface.
"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import JSONResponse

from database.database import (
    get_db_connection,
    get_all_documents,
    get_all_text_chunks,
    get_question_sessions,
    get_resource_values,
    get_resource_pdf_media,
)

from .display import build_resource_view
from .models import DocumentResponse, DocumentsListResponse

router = APIRouter(prefix="/api/documents", tags=["Documents"])


@router.get(
    "",
    response_model=DocumentsListResponse,
    summary="Liste des documents",
    description=(
        "Recupere la liste de tous les documents disponibles dans la base de donnees, "
        "avec leurs metadonnees (document_id, source_id, file_name, title, author, "
        "dates de creation/mise a jour). Le parametre with_question_sessions "
        "permet de ne lister que les documents ayant des sessions de questions "
        "predefinies."
    ),
)
async def get_document_list(with_question_sessions: bool = False):
    """Recupere la liste de tous les documents disponibles dans la base de donnees.

    Si with_question_sessions est vrai, ne retourne que les documents possedant
    au moins une session de questions predefinie (table question_sessions).
    """
    try:
        async with await get_db_connection() as conn:
            documents = await get_all_documents(conn)

        if with_question_sessions:
            sessions = await get_question_sessions()
            documents_with_sessions = {
                session["document_id"] for session in sessions
                if session["document_id"] is not None
            }
            documents = [
                doc for doc in documents
                if doc["document_id"] in documents_with_sessions
            ]

        document_responses = []
        for doc in documents:
            document_responses.append(DocumentResponse(
                document_id=doc["document_id"],
                source_id=doc["resource_id"],
                file_name=doc["file_name"],
                title=doc["title"],
                author=doc["creator"],
                created_at=str(doc["created_at"]),
                updated_at=str(doc["updated_at"])
            ))

        return DocumentsListResponse(
            documents=document_responses,
            count=len(document_responses),
            timestamp=datetime.now().isoformat()
        )
    except Exception as e:
        print(f"[{datetime.now().isoformat()}] ERREUR lors de la recuperation des documents: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Erreur lors de la recuperation des documents: {str(e)}"
        )


@router.get(
    "/{document_id}/chunks",
    summary="Liste les chunks d'un document",
    description=(
        "Retourne tous les chunks d'un document avec leur contenu "
        "(id, content, num_page, position_in_page, character_count, token_count, "
        "document_id, strategy_id, ...) pour permettre la selection d'un chunk precis. "
        "Le parametre optionnel strategy_id ne retourne que les chunks decoupes avec "
        "cette strategie de chunking (text_chunking_strategies.id)."
    ),
)
async def get_document_chunks(document_id: int, strategy_id: Optional[int] = None):
    """Recupere tous les chunks d'un document avec leur contenu,
    eventuellement filtres par strategie de chunking."""
    async with await get_db_connection() as conn:
        chunks = await get_all_text_chunks(conn, document_id, strategy_id)

    if not chunks:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Aucun chunk trouve pour le document {document_id}"
                   + (f" et la strategie {strategy_id}" if strategy_id is not None else ""),
        )

    return JSONResponse(content={
        "document_id": document_id,
        "strategy_id": strategy_id,
        "chunks": chunks,
        "count": len(chunks),
    })


@router.get(
    "/resource/{resource_id}/values",
    summary="Valeurs d'un resource pour sa page d'affichage",
    description=(
        "Retourne toutes les valeurs (table `value`, jointes a `property`) du "
        "resource demande, regroupees en sections (Titre - Sous-titre, Description, "
        "Auteurs sujets et disciplines, Lieux periodes et langues, Ou et comment "
        "consulter ce document) telles qu'affichees par la page document.html. "
        "Inclut aussi le titre de la page et le PDF associe (table `media`) s'il existe."
    ),
)
async def get_resource_values_page(resource_id: int):
    """Recupere les valeurs d'un resource et construit le payload de la page document."""
    async with await get_db_connection() as conn:
        rows = await get_resource_values(conn, resource_id)
        pdf_media = await get_resource_pdf_media(conn, resource_id)

    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Aucune valeur trouvee pour le resource_id {resource_id}",
        )

    view = build_resource_view(resource_id, rows, pdf_media)
    return JSONResponse(content={
        "resource_id": resource_id,
        "title": view["title"],
        "page_title": view["page_title"],
        "pdf": view["pdf"],
        "sections": view["sections"],
        "timestamp": datetime.now().isoformat(),
    })
