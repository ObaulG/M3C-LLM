"""
Services pour l'indexation des PDFs depuis M3C.
"""
import logging

import asyncio
import itertools
import json
import uuid
from pathlib import Path
from typing import Optional, List, Dict, Tuple, Iterator
from datetime import datetime

import aiohttp
from langchain_text_splitters import RecursiveCharacterTextSplitter

import database
from pricing import compute_embedding_cost_eur
from database.database import (
    VALID_TEXT_RESOURCE_ID,
    insert_chunks,
    insert_chunk_embedding_qdrant,
    insert_metadata_embedding_qdrant,
    insert_metadata_embeddings_batch_qdrant,
    insert_chunk_embeddings_batch_qdrant,
    get_pdf_url_for_resource,
    insert_text_document,
    get_or_create_chunking_strategy,
    ensure_qdrant_collection,
    qdrant_client,
    get_db_connection,
    get_chunks_for_document,
    get_resource_full_metadata,
    get_resource_ids_with_extracted_text,
    get_extracted_text_for_resource
)
from qdrant_client import models
from embedders import get_embedder_instance
from chunking_strategies import build_strategy_name, content_collection_name
from .sse_manager import sse_manager
from app.jobs.manager import (
    create_job as _create_job,
    get_job as _get_job,
    get_jobs_by_type as _get_jobs_by_type,
    get_all_jobs as _get_all_jobs,
    get_latest_job as _get_latest_job,
    update_job as _update_job,
)

logger = logging.getLogger(__name__)

# Taille des lots pour l'upsert Qdrant (l'API batch traite tous les textes en un seul job)
METADATA_BATCH_SIZE = 32

# Intervalle de polling du statut d'un job Batch API, en secondes
BATCH_API_POLL_INTERVAL_SECONDS = 30

# Statuts terminaux d'un job Batch API Mistral
BATCH_API_TERMINAL_STATUSES = {"SUCCESS", "FAILED", "TIMEOUT_EXCEEDED", "CANCELLED"}

# Statuts d'un job batch dont les résultats n'ont pas encore été intégralement
# récoltés dans Qdrant (HARVESTING = récolte interrompue en cours, SUCCESS =
# crash entre la complétion et le début de la récolte)
BATCH_JOB_PENDING_STATUSES = {"SUBMITTED", "QUEUED", "RUNNING", "SUCCESS", "HARVESTING"}

# Tokenizer pour le comptage des tokens
_TOKENIZER = None


def get_tokenizer():
    """Initialise et retourne le tokenizer Mistral pour le comptage des tokens."""
    global _TOKENIZER
    if _TOKENIZER is None:
        try:
            from transformers import AutoTokenizer
            _TOKENIZER = AutoTokenizer.from_pretrained("mistralai/Mistral-7B-v0.1")
        except ImportError:
            # Fallback : estimer le nombre de tokens comme environ 4 caractères par token
            _TOKENIZER = "fallback"
    return _TOKENIZER


def count_tokens(text: str) -> int:
    """Compte le nombre de tokens dans un texte."""
    tokenizer = get_tokenizer()
    if tokenizer == "fallback":
        # Estimation : environ 4 caractères par token pour l'anglais/français
        return max(1, len(text) // 4)
    return len(tokenizer.tokenize(text))


async def download_pdf(url: str, timeout: int = 300) -> bytes:
    """
    Télécharge un PDF de manière asynchrone.
    """
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            if response.status == 200:
                return await response.read()
            else:
                text = await response.text()
                raise Exception(f"HTTP {response.status} pour {url}: {text[:200]}")

async def download_pdf_stream(url: str, timeout: int = 300):
    """
    Télécharge un PDF de manière asynchrone en streaming.
    Retourne un générateur asynchrone pour FastAPI.
    """
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            if response.status == 200:
                # On lit le contenu par morceaux
                async for chunk in response.content.iter_chunked(8192):  # 8 Ko par morceau
                    yield chunk
            else:
                text = await response.text()
                raise Exception(f"HTTP {response.status} pour {url}: {text[:200]}")

def split_text_into_chunks(text: str, chunk_size: int, overlap: int) -> List[str]:
    """Découpe un texte en chunks avec recouvrement.

    Args:
        text: Texte à découper
        chunk_size: Taille maximale d'un chunk en caractères
        overlap: Nombre de caractères de recouvrement entre les chunks

    Returns:
        Liste des chunks
    """
    if not text or chunk_size <= 0:
        return []

    chunks = []
    start = 0
    overlap = min(overlap, chunk_size)  # Assurer que overlap <= chunk_size

    while start < len(text):
        end = min(start + chunk_size, len(text))
        chunk = text[start:end]
        chunks.append(chunk)
        if end >= len(text):
            break
        start = end - overlap

    return chunks

async def process_pdf_from_m3c(resource_id: int, chunk_size: int, overlap: int) -> Tuple[List[dict], str, Optional[str]]:
    """
    Télécharge un PDF depuis M3C, le découpe et retourne les chunks ainsi que le texte complet.
    Returns: (chunks, full_text, error)
    """
    logger.info("process_pdf_from_m3c")
    pdf_url = await get_pdf_url_for_resource(resource_id)
    if not pdf_url:
        return [], "", f"Aucun PDF trouvé pour resource_id {resource_id}"
    logger.info("%s %s", "pdf_url", pdf_url)

    try:
        pdf_content = await download_pdf(pdf_url)
    except Exception as e:
        return [], "", f"Erreur téléchargement PDF depuis {pdf_url}: {str(e)}"
    logger.info("pdf downloaded")

    temp_dir = Path("temp_pdfs")
    temp_dir.mkdir(exist_ok=True)
    temp_path = temp_dir / f"{resource_id}.pdf"
    
    try:
        with open(temp_path, 'wb') as f:
            f.write(pdf_content)
        logger.info("document écrit")
        from langchain_community.document_loaders import PyPDFLoader
        loader = PyPDFLoader(str(temp_path))
        documents = loader.load()
        
        if not documents:
            return [], "", f"Aucun document chargé depuis {pdf_url}"
        logger.info(f'{len(documents)} documents loaded: ')
        
        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=overlap,
            separators=["\n\n\n", "\n\n", "\n", " ", ""],
            length_function=len,
            keep_separator=False,
        )

        chunks = text_splitter.split_documents(documents)
        logger.info(f'Document découpé en {len(chunks)} chunks')

        result_chunks = []
        for i, chunk in enumerate(chunks):
            page_num = chunk.metadata.get("page", 0)
            content = chunk.page_content
            result_chunks.append({
                "content": content,
                "num_page": page_num + 1,
                "position_in_page": i,
                "token_count": count_tokens(content),
                "character_count": len(content),
                "metadata": {
                    "page": page_num + 1,
                    "resource_id": resource_id
                }
            })
        
        return result_chunks, None, None

    except Exception as e:
        logger.error("Erreur: %s", e)
        return [], "", f"Erreur traitement PDF: {str(e)}"
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except:
                pass


async def process_extracted_text_from_resource(resource_id: int, chunk_size: int, overlap: int) -> Tuple[List[dict], Optional[str], Optional[str]]:
    """
    Récupère le extracted_text d'un resource en base, le découpe en chunks et
    retourne les chunks ainsi que le texte complet.
    Même contrat que process_pdf_from_m3c.
    Returns: (chunks, full_text, error)
    """
    from langchain_core.documents import Document

    async with await get_db_connection() as conn:
        full_text = await get_extracted_text_for_resource(conn, resource_id)
    if not full_text or not full_text.strip():
        return [], None, f"Aucun extracted_text trouvé pour resource_id {resource_id}"

    try:
        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=overlap,
            separators=["\n\n\n", "\n\n", "\n", " ", ""],
            length_function=len,
            keep_separator=False,
        )
        chunks = text_splitter.split_documents([Document(page_content=full_text)])
        logger.info(f'extracted_text decoupé en {len(chunks)} chunks')

        result_chunks = []
        for i, chunk in enumerate(chunks):
            content = chunk.page_content
            result_chunks.append({
                "content": content,
                "num_page": 1,
                "position_in_page": i,
                "token_count": count_tokens(content),
                "character_count": len(content),
                "metadata": {
                    "page": 1,
                    "resource_id": resource_id
                }
            })

        return result_chunks, full_text, None

    except Exception as e:
        logger.error("Erreur: %s", e)
        return [], "", f"Erreur traitement extracted_text: {str(e)}"


# ============================================================================
# GESTION DES JOBS - Utilise le module central app.jobs
# ============================================================================


def create_indexing_job(job_type: str = "pdf-from-m3c", parameters: dict = None, total_items: int = None) -> str:
    """
    Crée un nouveau job d'indexation.
    
    Args:
        job_type: Catégorie de documents (ex: "pdf-from-m3c", "all-metadata", "all-with-text")
        parameters: Paramètres du job (chunk_size, chunk_overlap, embedder_name)
        total_items: Nombre total d'éléments à traiter (défaut: len(VALID_TEXT_RESOURCE_ID))
    
    Returns:
        job_id: L'ID unique du job créé
    """
    return _create_job(
        job_type="indexing",
        document_categories=[job_type],
        parameters=parameters or {},
        total_items=len(VALID_TEXT_RESOURCE_ID) if total_items is None else total_items
    )


def get_indexing_job(job_id: str) -> Optional[dict]:
    """
    Récupère un job par son ID.
    
    Args:
        job_id: L'ID du job à récupérer
    
    Returns:
        Le job sous forme de dict, ou None s'il n'existe pas
    """
    return _get_job(job_id)


def update_indexing_job(
    job_id: str,
    status: str,
    progress: dict = None,
    processed_items: int = None,
    id_embeddings_missing: list = None,
    error_message: str = None,
    total_items: int = None
) -> bool:
    """
    Met à jour un job existant.
    
    Args:
        job_id: L'ID du job à mettre à jour
        status: Nouveau statut (pending, running, completed, failed, cancelled)
        progress: Progression détaillée (optionnel)
        processed_items: Nombre d'éléments traités (optionnel)
        id_embeddings_missing: Liste des embeddings manquants (optionnel)
        error_message: Message d'erreur (optionnel)
        total_items: Nombre total d'éléments (optionnel, utile quand le total n'est connu qu'au démarrage du job)
    
    Returns:
        True si la mise à jour a réussi, False sinon
    """
    update_kwargs = {
        "status": status,
        "progress": progress,
        "processed_items": processed_items,
        "id_embeddings_missing": id_embeddings_missing,
        "error_message": error_message,
        "total_items": total_items
    }
    return _update_job(job_id, **update_kwargs)


def get_latest_job_by_type(job_type: str, exclude_status: list = None) -> Optional[dict]:
    """
    Récupère le job le plus récent d'un type donné ou d'une catégorie de documents.
    
    Args:
        job_type: Type de tâche (ex: "indexing") OU catégorie de documents (ex: "pdf-from-m3c")
        exclude_status: Liste des statuts à exclure (optionnel)
    
    Returns:
        Le job le plus récent sous forme de dict, ou None si aucun trouvé
    """
    # D'abord essayer de filtrer par job_type (nouvelle nomenclature)
    job = _get_latest_job(job_type, exclude_status)
    if job:
        return job
    
    # Sinon, essayer de filtrer par document_categories (compatibilité)
    # Chercher tous les jobs indexing et filtrer par document_categories
    indexing_jobs = _get_jobs_by_type("indexing")
    matching_jobs = [
        j for j in indexing_jobs 
        if job_type in j.get("document_categories", [])
        and (exclude_status is None or j.get("status") not in exclude_status)
    ]
    
    if matching_jobs:
        return max(matching_jobs, key=lambda j: j.get("created_at", ""))
    
    return None


def get_all_indexing_jobs(status_filter: str = None, category_filter: str = None) -> list:
    """
    Récupère tous les jobs d'indexation.
    
    Args:
        status_filter: Filtre optionnel par statut
        category_filter: Filtre optionnel par catégorie de documents
    
    Returns:
        Liste de tous les jobs
    """
    # Récupérer tous les jobs de type "indexing"
    all_jobs = _get_jobs_by_type("indexing")
    
    # Appliquer les filtres
    if status_filter:
        all_jobs = [job for job in all_jobs if job.get("status") == status_filter]
    
    if category_filter:
        all_jobs = [
            job for job in all_jobs 
            if category_filter in job.get("document_categories", [])
        ]
    
    return all_jobs


def clean_metadata_value(value):
    """
    Nettoie une valeur de métadonnée : trim et normalise les espaces.
    
    Args:
        value: La valeur à nettoyer (peut être None)
        
    Returns:
        La valeur nettoyée ou None si vide
    """
    if not value:
        return None
    # Trim et remplacer les espaces/retours à la ligne multiples par un seul espace
    cleaned = " ".join(str(value).strip().split())
    return cleaned if cleaned else None


# Limites de taille de la chaîne de métadonnées : garantit que le texte envoyé
# à l'embedder reste sous la limite d'entrée du modèle (mistral-embed : 8192
# tokens), même si une valeur en base contient un texte anormalement long
# (ex. un résumé ou un titre court contenant un livre entier).
MAX_METADATA_LINE_CHARS = 1000
MAX_METADATA_STRING_CHARS = 12000


def _truncate_text(text: str, max_chars: int, context: str) -> str:
    """Tronque un texte à max_chars caractères avec avertissement si dépassement."""
    if len(text) <= max_chars:
        return text
    logger.warning(f'Avertissement: métadonnée tronquée ({context}): {len(text)} -> {max_chars} caractères')
    return text[:max_chars - 1] + "…"


def build_metadata_string(metadata: dict) -> str:
    """
    Construit la chaîne de métadonnées d'un document pour l'embedding RAG.

    Format (voir app/README.md, section "Indexation des métadonnées") :
    - une métadonnée par ligne, sous la forme "Label: valeur" ;
    - les lignes dont la valeur est absente ou vide sont omises ;
    - creator, contributor et editor sont fusionnés sur une seule ligne "Auteurs"
      (séparateur "; ") ;
    - les autres propriétés multi-valuées sont séparées par ", ", sauf les
      mots-clés (subject) séparés par ", " sur la ligne "Mots-clés" ;
    - la ligne "Résumé" utilise abstract si présent, sinon description (fallback) ;
    - les valeurs sont nettoyées via clean_metadata_value (trim, espaces normalisés).

    Args:
        metadata: Dict {local_name: [valeurs]} retourné par get_resource_full_metadata

    Returns:
        Chaîne de caractères formatée pour l'embedding, ou "" si aucune métadonnée
    """
    from database.database import (
        METADATA_PROPERTIES,
        METADATA_AUTHORS_FIELDS,
    )

    def values_of(local_name):
        return [
            clean_metadata_value(v)
            for v in metadata.get(local_name, [])
            if clean_metadata_value(v)
        ]

    lines = []

    title = values_of("title")
    if title:
        lines.append(f"Titre: {", ".join(title)}")

    short_title = values_of("shortTitle")
    if short_title:
        lines.append(f"Titre court: {", ".join(short_title)}")

    alternative = values_of("alternative")
    if alternative:
        lines.append(f"Titre alternatif: {", ".join(alternative)}")

    authors = []
    for local_name in METADATA_AUTHORS_FIELDS:
        authors.extend(values_of(local_name))
    if authors:
        lines.append(f"Auteurs: {"; ".join(authors)}")

    translator = values_of("translator")
    if translator:
        lines.append(f"Traducteur: {", ".join(translator)}")

    edition = values_of("edition")
    if edition:
        lines.append(f"Édition: {", ".join(edition)}")

    date = values_of("date")
    if date:
        lines.append(f"Date: {", ".join(date)}")

    type_ = values_of("type")
    if type_:
        lines.append(f"Type: {", ".join(type_)}")

    language = values_of("language")
    if language:
        lines.append(f"Langue: {", ".join(language)}")

    publisher = values_of("publisher")
    if publisher:
        lines.append(f"Éditeur: {", ".join(publisher)}")

    audience = values_of("audience")
    if audience:
        lines.append(f"Audience: {", ".join(audience)}")

    education_level = values_of("educationLevel")
    if education_level:
        lines.append(f"Niveau éducatif: {", ".join(education_level)}")

    spatial = values_of("spatial")
    if spatial:
        lines.append(f"Couverture spatiale: {", ".join(spatial)}")

    temporal = values_of("temporal")
    if temporal:
        lines.append(f"Couverture temporelle: {", ".join(temporal)}")

    location = values_of("location")
    if location:
        lines.append(f"Lieu: {", ".join(location)}")

    subjects = values_of("subject")
    if subjects:
        lines.append(f"Mots-clés: {", ".join(subjects)}")

    abstract = values_of("abstract")
    description = values_of("description")
    summary = abstract or description
    if summary:
        lines.append(f"Résumé: {"; ".join(summary)}")

    lines = [
        _truncate_text(line, MAX_METADATA_LINE_CHARS, line.split(":", 1)[0])
        for line in lines
    ]

    return _truncate_text("\n".join(lines), MAX_METADATA_STRING_CHARS, "chaîne complète")


def _find_pending_batch_job(progress: dict) -> Optional[dict]:
    """
    Retourne la première entrée de progress["batch_jobs"] dont les résultats
    n'ont pas encore été récoltés, ou None.
    """
    for batch_job in progress.get("batch_jobs", []):
        if batch_job.get("status") in BATCH_JOB_PENDING_STATUSES:
            return batch_job
    return None

async def _await_batch_job(job_id: str, progress: dict, embedder, batch_job_id: str) -> dict:
    """
    Poll le job Batch API jusqu'à un statut terminal.

    Le statut est persisté dans progress à chaque itération via update_indexing_job,
    ce qui permet de reprendre le suivi après un redémarrage du serveur.

    Args:
        job_id: L'ID du job d'indexation
        progress: Le dict de progression du job (mis à jour en place)
        embedder: L'embedder supportant la Batch API
        batch_job_id: L'identifiant du job Batch API Mistral

    Returns:
        Dict {id, status, output_file, errors_file} au statut terminal
    """
    batch_entry = next(
        (bj for bj in progress.get("batch_jobs", []) if bj.get("batch_job_id") == batch_job_id),
        None
    )
    if batch_entry is not None:
        logger.info(f"Suivi du job batch {batch_job_id} (statut persisté : {batch_entry.get('status')})")
    while True:
        status_info = await asyncio.to_thread(embedder.get_batch_job_status, batch_job_id)
        logger.info(f"Job batch {batch_job_id} : statut {status_info['status']}")
        if batch_entry is not None:
            batch_entry["status"] = status_info["status"]
        update_indexing_job(job_id, "running", progress=progress)
        if status_info["status"] in BATCH_API_TERMINAL_STATUSES:
            return status_info
        await asyncio.sleep(BATCH_API_POLL_INTERVAL_SECONDS)

async def _harvest_batch_results(
    job_id: str,
    progress: dict,
    embedder,
    batch_job_id: str,
    collection_name: str,
    model_name: str,
) -> dict:
    """
    Télécharge le fichier de résultats d'un job Batch API complété et upserte
    les embeddings dans Qdrant, par lots de METADATA_BATCH_SIZE.

    Le fichier JSONL est parsé ligne par ligne : une seule ligne tient en mémoire
    à la fois (plus un lot d'embeddings en cours d'upsert). Les custom_id du
    fichier sont les resource_id soumis. Les items déjà marqués "completed"
    dans progress sont ignorés, ce qui rend la récolte idempotente en cas de
    reprise après interruption. Les contenus sont reconstruits depuis la BDD
    (get_resource_full_metadata + build_metadata_string), de façon déterministe.

    Args:
        job_id: L'ID du job d'indexation
        progress: Le dict de progression du job (mis à jour en place)
        embedder: L'embedder supportant la Batch API
        batch_job_id: L'identifiant du job Batch API Mistral (statut SUCCESS)
        collection_name: Le nom de la collection Qdrant cible
        model_name: Le nom du modèle d'embedding

    Returns:
        Dict {processed: nombre d'items complétés, errors: liste des erreurs}
    """
    errors = []
    processed = 0
    skipped_completed = 0
    result_iter: Iterator = embedder.iter_batch_results(batch_job_id)
    logger.info(f'Récupération des résultats du job batch {batch_job_id}')

    async with await get_db_connection() as conn:
        while True:
            chunk = await asyncio.to_thread(
                lambda: list(itertools.islice(result_iter, METADATA_BATCH_SIZE))
            )
            if not chunk:
                break

            resource_ids = []
            embeddings = []
            contents = []
            for custom_id, embedding, error in chunk:
                if progress.get(str(custom_id), {}).get("status") == "completed":
                    skipped_completed += 1
                    continue
                if error is not None:
                    progress[str(custom_id)] = {
                        "status": "failed",
                        "error": f"Batch API: {error}",
                        "processed_at": datetime.now().isoformat()
                    }
                    errors.append(f"Resource {custom_id}: {error}")
                    continue
                try:
                    metadata = await get_resource_full_metadata(conn, int(custom_id))
                    metadata_string = build_metadata_string(metadata)
                    if not metadata_string:
                        raise ValueError("La chaîne de métadonnées est vide")
                except (ValueError, TypeError) as e:
                    progress[str(custom_id)] = {
                        "status": "failed",
                        "error": str(e),
                        "processed_at": datetime.now().isoformat()
                    }
                    errors.append(f"Resource {custom_id}: {str(e)}")
                    continue
                resource_ids.append(int(custom_id))
                embeddings.append(embedding)
                contents.append(metadata_string)

            if not resource_ids:
                continue

            try:
                await insert_metadata_embeddings_batch_qdrant(
                    resource_ids=resource_ids,
                    model_name=model_name,
                    embeddings=embeddings,
                    contents=contents,
                    collection_name=collection_name,
                )
                for resource_id in resource_ids:
                    progress[str(resource_id)] = {
                        "status": "completed",
                        "chunks_count": 1,
                        "embeddings_count": 1,
                        "processed_at": datetime.now().isoformat()
                    }
                processed += len(resource_ids)
                logger.info(f'Lot sauvegardé ({len(resource_ids)} embeddings)')
            except Exception as e:
                errors.append(f"Lot Qdrant {resource_ids[0]}-{resource_ids[-1]}: {str(e)}")
                for resource_id in resource_ids:
                    progress[str(resource_id)] = {
                        "status": "failed",
                        "error": str(e),
                        "processed_at": datetime.now().isoformat()
                    }

            update_indexing_job(job_id, "running", progress=progress)

    logger.error("%s", f"Résultats du job batch {batch_job_id} récupérés : "
        f"{processed} embeddings sauvegardés dans Qdrant"
        + (f", {skipped_completed} items déjà complétés ignorés" if skipped_completed else "")
        + (f", {len(errors)} items en erreur" if errors else ""))

    return {"processed": processed, "errors": errors}

async def process_metadata_indexing_job(job_id: str, embedder_name: str, resource_ids: Optional[List[int]] = None, all_items: bool = False):
    """
    Traite un job d'indexation (création d'embeddings) des métadonnées de chaque item.
    
    Pour chaque resource_id, récupère les métadonnées, construit une chaîne formatée,
    génère l'embedding et le sauvegarde dans Qdrant (par lots).
    
    Si l'embedder supporte la Batch API Mistral, les embeddings sont générés via
    un job batch : l'identifiant du job batch est persisté dans progress["batch_jobs"]
    avant tout polling, ce qui permet de reprendre le suivi et la récolte des
    résultats après un redémarrage du serveur sans re-soumettre les textes.
    
    Args:
        job_id: L'ID du job à traiter
        embedder_name: Le nom de l'embedding model à utiliser
        resource_ids: Liste optionnelle de resource_ids à traiter. Si None, traite tous les VALID_TEXT_RESOURCE_ID.
        all_items: Si True, traite TOUS les documents présents en BDD
            (tous les resource_id avec au moins une valeur publique dans `value`),
            en ignorant resource_ids et VALID_TEXT_RESOURCE_ID.
        
    Returns:
        Dict avec le résultat du traitement
    """
    from database.database import get_db_connection, get_all_document_ids
    
    job = get_indexing_job(job_id)
    if not job:
        raise Exception(f"Job {job_id} non trouvé")

    if job["status"] == "completed":
        return {"success": True, "message": "Job déjà terminé", "job_id": job_id, "processed_items": job["processed_items"]}

    if job["status"] == "cancelled":
        return {"success": False, "message": "Job annulé", "job_id": job_id, "processed_items": job["processed_items"]}

    # Autoriser la reprise des jobs "failed" ou "running" - les mettre à jour en "running"
    update_indexing_job(job_id, "running")

    progress = job.get("progress", {})
    if not progress:
        progress = {}

    processed_count = job.get("processed_items", 0)
    errors = []
    all_missing_embeddings = []

    # Liste des resource_ids à traiter : tous les items de la BDD, sélection explicite,
    # ou tous les VALID_TEXT_RESOURCE_ID
    if all_items:
        async with await get_db_connection() as conn:
            selected_resource_ids = await get_all_document_ids(conn)
    elif resource_ids is None:
        selected_resource_ids = list(VALID_TEXT_RESOURCE_ID)
    else:
        valid_set = set(VALID_TEXT_RESOURCE_ID)
        known = [rid for rid in VALID_TEXT_RESOURCE_ID if rid in set(resource_ids)]
        unknown = [rid for rid in resource_ids if rid not in valid_set]
        selected_resource_ids = known + unknown

    total_resources = len(selected_resource_ids)

    # En mode all_items, le total n'est connu qu'après l'énumération des documents
    if all_items:
        update_indexing_job(job_id, "running", total_items=total_resources)

    # récupérer l'embedder
    try:
        embedder = get_embedder_instance(embedder_name)
    except ValueError as e:
        errors.append(f"embedder_name invalide - {e}")
        return {"success": False, "message": "Job annulé", "job_id": job_id, "processed_items": job["processed_items"], "errors": errors}

    model_name = embedder.name

    # Créer la collection Qdrant
    vector_size = embedder.dimension
    collection_name = f"MD-{model_name}-{vector_size}"
    await ensure_qdrant_collection(collection_name, vector_size)

    batch_api_used = bool(getattr(embedder, "supports_batch_api", False))
    pending_batch_job = _find_pending_batch_job(progress) if batch_api_used else None

    all_docs = []

    ids_to_build = [] if pending_batch_job is not None else selected_resource_ids
    if pending_batch_job is not None:
        logger.info(f"Job d'indexation repris : job batch {pending_batch_job['batch_job_id']} (statut {pending_batch_job.get('status')}, {pending_batch_job.get('items_count', '?')} items soumis) - aucune nouvelle soumission")
    for i, resource_id in enumerate(ids_to_build):
        resource_id_str = str(resource_id)
        logger.info(f'Métadonnées {i + 1}/{total_resources} - resource_id {resource_id_str}')

        # Vérifier si déjà complété
        doc_progress = progress.get(resource_id_str, {})
        if doc_progress.get("status") == "completed":
            processed_count += 1
            logger.info("already completed")
            continue

        # Mettre à jour status en processing sur ce document
        progress[resource_id_str] = {
            "status": "processing",
            "started_at": datetime.now().isoformat()
        }

        try:
            # Récupérer les métadonnées
            async with await get_db_connection() as conn:
                metadata = await get_resource_full_metadata(conn, resource_id)
                doc_id = await database.get_document_id_from_resource_id(conn, resource_id_str)
            if not metadata:
                raise ValueError("Aucune métadonnée trouvée pour ce resource_id")

            # Construire la chaîne de métadonnées
            metadata_string = build_metadata_string(metadata)

            if not metadata_string:
                raise ValueError("La chaîne de métadonnées est vide")

            all_docs.append({
                "resource_id": resource_id,
                "resource_id_str": resource_id_str,
                "content": metadata_string,
                "document_id": doc_id,
            })

        except Exception as e:
            errors.append(f"Resource {resource_id}: {str(e)}")
            progress[resource_id_str] = {
                "status": "failed",
                "error": str(e),
                "processed_at": datetime.now().isoformat()
            }
            logger.error(f'Erreur pour {resource_id_str}: {str(e)}')

        if (i + 1) % METADATA_BATCH_SIZE == 0:
            update_indexing_job(
                job_id, "running",
                progress=progress,
                processed_items=processed_count
            )

    if batch_api_used:
        if pending_batch_job is None and all_docs:
            try:
                batch_job_id = await asyncio.to_thread(
                    embedder.create_batch_job,
                    [doc["content"] for doc in all_docs],
                    [doc["resource_id_str"] for doc in all_docs],
                )
            except Exception as e:
                errors.append(f"Soumission du job batch: {str(e)}")
                for doc in all_docs:
                    progress[doc["resource_id_str"]] = {
                        "status": "failed",
                        "error": f"Soumission du job batch: {str(e)}",
                        "processed_at": datetime.now().isoformat()
                    }
                logger.error(f'Erreur à la soumission du job batch: {str(e)}')
            else:
                pending_batch_job = {
                    "batch_job_id": batch_job_id,
                    "embedder": model_name,
                    "status": "SUBMITTED",
                    "submitted_at": datetime.now().isoformat(),
                    "items_count": len(all_docs),
                }
                progress.setdefault("batch_jobs", []).append(pending_batch_job)

                total_input_tokens = sum(count_tokens(doc["content"]) for doc in all_docs)
                cost = compute_embedding_cost_eur(embedder.model_id, total_input_tokens, batch_api=True)
                if cost is not None:
                    cost["model"] = embedder.model_id
                    cost["batch_api"] = True
                    progress["cost"] = cost
                    logger.info(f"Coût estimé des embeddings: {cost['total_eur']} EUR ({total_input_tokens} tokens)")

                update_indexing_job(job_id, "running", progress=progress, processed_items=processed_count)
                logger.info(f'Batch API : job {batch_job_id} soumis pour {len(all_docs)} documents')

        if pending_batch_job is not None:
            batch_job_id = pending_batch_job["batch_job_id"]
            try:
                status_info = await _await_batch_job(job_id, progress, embedder, batch_job_id)
            except Exception as e:
                status_info = None
                errors.append(f"Suivi du job batch {batch_job_id}: {str(e)}")
                logger.error(f'Erreur pendant le suivi du job batch {batch_job_id}: {str(e)}')

            if status_info is None:
                # Statut inconnu : l'entrée conserve son dernier statut connu,
                # une reprise du job re-pollera le même job batch sans re-soumettre
                update_indexing_job(job_id, "running", progress=progress, processed_items=processed_count)
            else:
                pending_batch_job["status"] = status_info["status"]
                pending_batch_job["polled_at"] = datetime.now().isoformat()

                if status_info["status"] != "SUCCESS":
                    errors.append(f"Job Batch API {batch_job_id} terminé avec le statut {status_info['status']}")
                else:
                    pending_batch_job["status"] = "HARVESTING"
                    update_indexing_job(job_id, "running", progress=progress, processed_items=processed_count)
                    try:
                        harvested = await _harvest_batch_results(
                            job_id, progress, embedder, batch_job_id,
                            collection_name, model_name,
                        )
                    except Exception as e:
                        errors.append(f"Récolte du job batch {batch_job_id}: {str(e)}")
                        logger.error(f'Erreur pendant la récolte du job batch {batch_job_id}: {str(e)}')
                    else:
                        errors.extend(harvested["errors"])
                        processed_count += harvested["processed"]
                        pending_batch_job["status"] = "HARVESTED"
                        pending_batch_job["harvested_at"] = datetime.now().isoformat()

                update_indexing_job(job_id, "running", progress=progress, processed_items=processed_count)

    elif all_docs:
        try:
            total_input_tokens = sum(count_tokens(doc["content"]) for doc in all_docs)
            cost = compute_embedding_cost_eur(embedder.model_id, total_input_tokens, batch_api=False)
            if cost is not None:
                cost["model"] = embedder.model_id
                cost["batch_api"] = False
                progress["cost"] = cost
                logger.info(f"Coût des embeddings: {cost['total_eur']} EUR ({total_input_tokens} tokens)")

            for batch_start in range(0, len(all_docs), METADATA_BATCH_SIZE):
                batch_docs = all_docs[batch_start:batch_start + METADATA_BATCH_SIZE]
                try:
                    batch_embeddings = embedder.embed_batch(
                        [doc["content"] for doc in batch_docs]
                    )
                except Exception as e:
                    errors.append(f"Lot {batch_docs[0]['resource_id']}-{batch_docs[-1]['resource_id']}: {str(e)}")
                    for doc in batch_docs:
                        progress[doc["resource_id_str"]] = {
                            "status": "failed",
                            "error": str(e),
                            "processed_at": datetime.now().isoformat()
                        }
                    continue

                try:
                    result = await insert_metadata_embeddings_batch_qdrant(
                        resource_ids=[doc["resource_id"] for doc in batch_docs],
                        model_name=model_name,
                        embeddings=batch_embeddings,
                        contents=[doc["content"] for doc in batch_docs],
                        collection_name=collection_name,
                    )
                    logger.info(f'Lot sauvegardé ({len(batch_docs)} embeddings) - operation_id: {result.operation_id}')

                    for doc in batch_docs:
                        progress[doc["resource_id_str"]] = {
                            "status": "completed",
                            "chunks_count": 1,
                            "embeddings_count": 1,
                            "document_id": doc["document_id"],
                            "processed_at": datetime.now().isoformat()
                        }
                        processed_count += 1

                except Exception as e:
                    errors.append(f"Lot {batch_docs[0]['resource_id']}-{batch_docs[-1]['resource_id']}: {str(e)}")
                    for doc in batch_docs:
                        progress[doc["resource_id_str"]] = {
                            "status": "failed",
                            "error": str(e),
                            "processed_at": datetime.now().isoformat()
                        }
                    logger.error(f'Erreur pour le lot: {str(e)}')

        except Exception as e:
            errors.append(f"Génération des embeddings: {str(e)}")
            logger.error(f'Erreur pour les embeddings: {str(e)}')

        update_indexing_job(
            job_id, "running",
            progress=progress,
            processed_items=processed_count
        )

    processed_count = sum(
        1 for v in progress.values()
        if isinstance(v, dict) and v.get("status") == "completed"
    )

    total_resources = len(selected_resource_ids)
    status = "completed" if processed_count == total_resources and not errors else "failed"
    error_msg = "; ".join(errors) if errors else None

    update_indexing_job(
        job_id, status,
        progress=progress,
        processed_items=processed_count,
        error_message=error_msg
    )

    await sse_manager.send_event(
        job_id,
        "job_completed",
        {
            "job_id": job_id,
            "status": status,
            "processed_items": processed_count,
            "total_items": total_resources,
            "timestamp": datetime.now().isoformat()
        }
    )

    return {
        "success": status == "completed",
        "message": f"Job {status}",
        "job_id": job_id,
        "processed_items": processed_count,
        "total_items": total_resources,
        "errors": errors,
        "cost": progress.get("cost")
    }


async def process_pdf_indexing_job(job_id: str, chunk_size: int, overlap: int, embedder_name: str):
    """
    Traite un job d'indexation de PDFs depuis M3C avec reprise automatique.
    """
    return await _process_content_indexing_job(job_id, chunk_size, overlap, embedder_name, content_source="pdf")


async def process_all_with_text_indexing_job(job_id: str, chunk_size: int, overlap: int, embedder_name: str):
    """
    Traite un job d'indexation du contenu extrait (extracted_text) des resources
    qui en disposent, avec reprise automatique.
    """
    return await _process_content_indexing_job(job_id, chunk_size, overlap, embedder_name, content_source="extracted_text")


async def _process_content_indexing_job(job_id: str, chunk_size: int, overlap: int, embedder_name: str, content_source: str = "pdf"):
    """
    Traite un job d'indexation de contenu avec reprise automatique.

    Args:
        content_source: "pdf" (PDFs téléchargés depuis M3C, source_type "pdf")
            ou "extracted_text" (texte extrait déjà en base, source_type "extracted_text").
    """
    from database.database import get_db_connection
    
    job = get_indexing_job(job_id)
    if not job:
        raise Exception(f"Job {job_id} non trouvé")

    if job["status"] == "completed":
        return {"success": True, "message": "Job déjà terminé", "job_id": job_id, "processed_items": job["processed_items"]}
    
    if job["status"] == "cancelled":
        return {"success": False, "message": "Job annulé", "job_id": job_id, "processed_items": job["processed_items"]}
    
    # Autoriser la reprise des jobs "failed" ou "running" - les mettre à jour en "running"
    update_indexing_job(job_id, "running")
    
    progress = job.get("progress", {})
    if not progress:
        progress = {}
    
    processed_count = job.get("processed_items", 0)
    errors = []
    all_missing_embeddings = []

    # récupérer l'embedder
    try:
        embedder = get_embedder_instance(embedder_name)
        logger.info("%s", embedder)
    except ValueError as e:
        logger.info(f'embedder_name invalide - {e}')
        errors.append(f"embedder_name invalide - {e}")
        return {"success": False, "message": "Job annulé", "job_id": job_id, "processed_items": job["processed_items"], errors: errors}

    model_name = embedder.name
    # retrouver le chunking_strategy_id
    # Créer la stratégie de chunking
    strategy_name = build_strategy_name(chunk_size, overlap)
    async with await get_db_connection() as conn:
        chunking_strategy_id = await get_or_create_chunking_strategy(
            conn,
            strategy_name,
            "character",
            chunk_size,
            chunk_size,
            overlap
        )
        if not chunking_strategy_id:
            raise ValueError("erreur avec mysql : get_or_create_chunking_strategy a retourné None")

    if content_source == "extracted_text":
        async with await get_db_connection() as conn:
            resource_ids = await get_resource_ids_with_extracted_text(conn)
        source_type = "extracted_text"
    else:
        resource_ids = VALID_TEXT_RESOURCE_ID
        source_type = "pdf"

    for i, resource_id in enumerate(resource_ids):
        resource_id_str = str(resource_id)
        # Récupérer le document_id correspondant
        async with await get_db_connection() as conn:
            doc_id = await database.get_document_id_from_resource_id(conn, resource_id_str)

        logger.info(f'Document {i + 1}/{len(resource_ids)} - resource_id {resource_id_str} - document_id {doc_id}')

        # Vérifier si déjà complété
        doc_progress = progress.get(resource_id_str, {})
        if doc_progress.get("status") == "completed":
            processed_count += 1
            logger.info("already completed")
            continue

        # Mettre à jour status en processing sur ce document
        progress[resource_id_str] = {
            "status": "processing",
            "started_at": datetime.now().isoformat()
        }
        update_indexing_job(job_id, "running", progress=progress)

        # vérifier la présence des chunks dans mysql
        async with await get_db_connection() as conn:
            existing_chunks = await get_chunks_for_document(doc_id, conn, chunking_strategy_id)
            logger.info(f'{len(existing_chunks)} chunks trouvés')

        # Si les chunks n'existent pas, les créer
        if not existing_chunks:
            try:
                if content_source == "extracted_text":
                    chunks_data, full_text, error = await process_extracted_text_from_resource(resource_id, chunk_size, overlap)
                else:
                    chunks_data, full_text, error = await process_pdf_from_m3c(resource_id, chunk_size, overlap)
            except OSError as e:
                logger.error(f'La connexion à la DB MySQL a échoué - {e}')
                errors.append(f"La connexion à la DB MySQL a échoué - {e}")
                progress[resource_id_str] = {
                    "status": "failed",
                    "error": f"La connexion à la DB MySQL a échoué - {e}",
                    "processed_at": datetime.now().isoformat()
                }
                continue

            if error:
                progress[resource_id_str] = {
                    "status": "failed",
                    "error": error,
                    "processed_at": datetime.now().isoformat()
                }
                errors.append(f"Resource {resource_id}: {error}")
                continue

            if not chunks_data:
                progress[resource_id_str] = {
                    "status": "failed",
                    "error": "Aucun chunk généré",
                    "processed_at": datetime.now().isoformat()
                }
                errors.append(f"Resource {resource_id}: Aucun chunk généré")
                continue

            logger.info("PDF retrieved")
            
            # Insérer le document texte
            conn = await get_db_connection()
            try:
                doc_id = await insert_text_document(
                    conn, source_type, str(resource_id),
                    "".join([chunk["content"] for chunk in chunks_data])
                )
                if not doc_id:
                    raise ValueError("insert_text_document a retourné None")
            except Exception as e:
                errors.append(f"Resource {resource_id}: {e}")
                progress[resource_id_str] = {
                    "status": "failed",
                    "error": f"Erreur insertion document: {e}",
                    "processed_at": datetime.now().isoformat()
                }
                continue
            except Exception as e:
                errors.append(f"Resource {resource_id}: {e}")
                progress[resource_id_str] = {
                    "status": "failed",
                    "error": f"Erreur création stratégie: {e}",
                    "processed_at": datetime.now().isoformat()
                }
                continue

            # Insérer les chunks en BDD
            try:
                chunks_data_for_db = []
                for chunk_info in chunks_data:
                    chunk_id = str(uuid.uuid4())
                    chunks_data_for_db.append((
                        chunk_id,
                        doc_id,
                        chunking_strategy_id,
                        chunk_info["content"],
                        chunk_info["num_page"],
                        chunk_info["position_in_page"],
                        chunk_info["token_count"],
                        chunk_info["character_count"]
                    ))
                await insert_chunks(conn, chunks_data_for_db)
                logger.info("chunks inserted in mySQL")
            except Exception as e:
                errors.append(f"Resource {resource_id}: {e}")
                progress[resource_id_str] = {
                    "status": "failed",
                    "error": f"Erreur insertion chunks: {e}",
                    "processed_at": datetime.now().isoformat()
                }
                continue
        else:
            logger.info(f'Chunking déjà terminé pour {resource_id_str} avec stratégie {chunking_strategy_id}')

        logger.info("Création des points dans Qdrant")
        # Dans TOUS les cas, récupérer les chunks depuis la BDD
        try:
            if not existing_chunks:
                async with await get_db_connection() as conn:
                    existing_chunks = await get_chunks_for_document(doc_id, conn, chunking_strategy_id)
            
                if not existing_chunks:
                    errors.append(f"Resource {resource_id}: Aucun chunk trouvé pour document_id {doc_id}")
                    progress[resource_id_str] = {
                        "status": "failed",
                        "error": "Aucun chunk trouvé en BDD",
                        "processed_at": datetime.now().isoformat()
                    }
                    continue
            
            # Convertir les chunks au format attendu pour l'embedding
            chunks = []
            chunk_ids = []
            for chunk in existing_chunks:
                chunk_id = chunk.get("id") or str(uuid.uuid4())
                chunk_ids.append(chunk_id)
                chunks.append({
                    "content": chunk.get("content", ""),
                    "num_page": chunk.get("num_page", 0),
                    "position_in_page": chunk.get("position_in_page", 0),
                    "token_count": chunk.get("token_count", 0),
                    "character_count": chunk.get("character_count", 0),
                    "metadata": chunk.get("metadata", {})
                })
            
            logger.info(f'Récupéré {len(chunks)} chunks pour {resource_id_str}')
            
        except Exception as e:
            errors.append(f"Resource {resource_id}: Erreur récupération chunks - {str(e)}")
            progress[resource_id_str] = {
                "status": "failed",
                "error": f"Erreur récupération chunks: {str(e)}",
                "processed_at": datetime.now().isoformat()
            }
            continue

        # 5. Créer la collection Qdrant avec le bon format
        vector_size = embedder.dimension
        collection_name = content_collection_name(model_name, vector_size)

        try:
            await ensure_qdrant_collection(collection_name, vector_size)
        except Exception as e:
            errors.append(f"Resource {resource_id}: Erreur création collection Qdrant - {str(e)}")
            progress[resource_id_str] = {
                "status": "failed",
                "error": f"Erreur création collection Qdrant",
                "processed_at": datetime.now().isoformat()
            }
            continue

        # 6. Traiter les embeddings 1 par 1
        id_missing_embeddings = []
        for i, chunk_info in enumerate(chunks):
            chunk_id = chunk_ids[i]
            logger.info("%s %s", "chunk", i)
            try:
                # Générer l'embedding
                embedding = embedder.embed(chunk_info["content"])
                
                # Insérer dans Qdrant (avec la stratégie de chunking dans le payload,
                # pour permettre une récupération filtrée par stratégie)
                result = await insert_chunk_embedding_qdrant(
                    chunk_id=chunk_id,
                    document_id=doc_id,
                    model_name=model_name,
                    embedding=embedding,
                    content=chunk_info["content"],
                    num_page=chunk_info["num_page"],
                    position_in_page=chunk_info["position_in_page"],
                    token_count=chunk_info["token_count"],
                    metadata=chunk_info.get("metadata", {}),
                    collection_name=collection_name,
                    strategy_id=chunking_strategy_id
                )
                logger.info(f'chunk {i} - operation_id: {result.operation_id}')
                
            except Exception as e:
                errors.append(f"Resource {resource_id} chunk {i}: Erreur - {str(e)}")
                id_missing_embeddings.append(chunk_id)

        all_missing_embeddings.extend(id_missing_embeddings)

        progress[resource_id_str] = {
            "status": "completed",
            "chunks_count": len(chunks),
            "id_missing_embeddings": id_missing_embeddings,
            "chunking_completed": True,
            "chunking_strategy_id": chunking_strategy_id,
            "text_document_id": doc_id,
            "processed_at": datetime.now().isoformat()
        }
        processed_count += 1

        if processed_count % 3 == 0 or errors:
            update_indexing_job(
                job_id, "running",
                progress=progress,
                processed_items=processed_count
            )

    total_resources = len(resource_ids)
    status = "completed" if processed_count == total_resources and not all_missing_embeddings else "failed"
    error_msg = "; ".join(errors) if errors else None

    update_indexing_job(
        job_id, status,
        progress=progress,
        processed_items=processed_count,
        error_message=error_msg
    )

    # Envoyer notification SSE
    await sse_manager.send_event(
        job_id,
        "job_completed",
        {
            "job_id": job_id,
            "status": status,
            "processed_items": processed_count,
            "total_items": total_resources,
            "missing_embeddings_count": len(all_missing_embeddings),
            "timestamp": datetime.now().isoformat()
        }
    )

    return {
        "success": status == "completed",
        "job_id": job_id,
        "processed_items": processed_count,
        "total_items": total_resources,
        "errors": errors
    }



async def get_indexed_documents_overview() -> dict:
    """
    Construit l'état d'indexation de chaque document (resource_id) :

    - chunks_count / chunking_strategies : chunks présents dans MySQL (text_chunks)
    - content_embedders : embedders utilisés pour le contenu (collections Qdrant "LD-<model>-<dim>")
    - metadata_embedders : embedders utilisés pour les métadonnées (collections "MD-<model>-<dim>")
    - title / creator : métadonnées de base du document
    """
    from database.database import get_resource_basic_metadata

    overview = {}

    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT td.id, td.source_id, COUNT(tc.id)
                FROM text_documents td
                LEFT JOIN text_chunks tc ON tc.document_id = td.id
                GROUP BY td.id, td.source_id
            """)
            doc_rows = await cur.fetchall()


    # Documents avec chunks en MySQL (contenu indexé)
    docs_with_chunks = {}
    for document_id, source_id, chunks_count in doc_rows:
        docs_with_chunks[str(source_id)] = {
            "document_id": document_id,
            "chunks_count": chunks_count,
        }

    # Parcourir les collections Qdrant pour retrouver les embedders utilisés
    ld_embedders_by_resource = {}
    md_embedders_by_resource = {}
    resource_id_by_doc_id = {
        info["document_id"]: resource_id
        for resource_id, info in docs_with_chunks.items()
    }
    try:
        collections = qdrant_client.get_collections().collections
    except Exception as e:
        logger.error(f'Erreur récupération collections Qdrant: {e}')
        collections = []

    for collection in collections:
        name = collection.name
        points, next_offset = None, None
        while True:
            try:
                points, next_offset = qdrant_client.scroll(
                    collection_name=name,
                    offset=next_offset,
                    limit=256,
                    with_payload=True,
                    with_vectors=False,
                )
            except Exception as e:
                logger.error(f'Erreur scroll collection {name}: {e}')
                break

            for p in points:
                payload = p.payload or {}
                if name.startswith("LD-"):
                    doc_id = payload.get("document_id")
                    if isinstance(doc_id, (list, tuple)):
                        doc_id = doc_id[0] if doc_id else None
                    resource_id = resource_id_by_doc_id.get(doc_id)
                    if resource_id is None:
                        continue
                    ld_embedders_by_resource.setdefault(resource_id, set()).add(name)
                elif name.startswith("MD-"):
                    resource_id = str((payload.get("metadata") or {}).get("resource_id", ""))
                    if not resource_id or resource_id == "None":
                        continue
                    md_embedders_by_resource.setdefault(resource_id, set()).add(name)

            if not next_offset:
                break

    # Rassembler par resource_id
    all_resource_ids = set(docs_with_chunks.keys())
    all_resource_ids.update(ld_embedders_by_resource.keys())
    all_resource_ids.update(md_embedders_by_resource.keys())

    async with await get_db_connection() as conn:
        for resource_id in sorted(all_resource_ids, key=lambda x: int(x) if str(x).isdigit() else float('inf')):
            try:
                basic = await get_resource_basic_metadata(conn, int(resource_id))
            except (ValueError, TypeError):
                basic = {"title": None, "creator": None, "created_at": None}

            doc_info = docs_with_chunks.get(resource_id, {})
            overview[resource_id] = {
                "resource_id": resource_id,
                "document_id": doc_info.get("document_id"),
                "title": basic.get("title"),
                "creator": basic.get("creator"),
                "chunks_count": doc_info.get("chunks_count", 0),
                "content_embedders": sorted(ld_embedders_by_resource.get(resource_id, [])),
                "metadata_embedders": sorted(md_embedders_by_resource.get(resource_id, [])),
                "metadata_indexed": bool(md_embedders_by_resource.get(resource_id)),
            }

    return {
        "documents": overview,
        "count": len(overview),
    }
