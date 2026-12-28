from typing import Optional, List, Dict, Any, Tuple
import asyncio
import json
import os
import weakref
import aiomysql
import uuid
from qdrant_client import QdrantClient, models

from knowledge.interpretability import (
    compute_status,
    compute_uncertainty,
    declared_status_to_score,
    detect_conflict,
)

# Configuration de la base de données MySQL (via variables d'environnement)
DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "3306")),
    "db": os.getenv("DB_NAME", "m3c_database"),
    "user": os.getenv("DB_USER", "OBL"),
    "password": os.getenv("DB_PASSWORD", "azerty"),
    "autocommit": True,
    # Forcer l'encodage de la connexion : sans charset explicite, aiomysql
    # utilise latin1 par defaut et les caracteres accentues sont corrompus.
    "charset": "utf8mb4"
}

# Configuration Qdrant (via variables d'environnement)
# Deux modes :
#   - host/port : Qdrant auto-hébergé (ex: localhost:6333)
#   - url + api_key : Qdrant Cloud (ex: https://xxx.cloud.qdrant.io)
QDRANT_CONFIG = {}
_qdrant_url = os.getenv("QDRANT_URL")
if _qdrant_url:
    QDRANT_CONFIG["url"] = _qdrant_url
    _qdrant_api_key = os.getenv("QDRANT_API_KEY")
    if _qdrant_api_key:
        QDRANT_CONFIG["api_key"] = _qdrant_api_key
else:
    QDRANT_CONFIG["host"] = os.getenv("QDRANT_HOST", "localhost")
    QDRANT_CONFIG["port"] = int(os.getenv("QDRANT_PORT", "6333"))
    _qdrant_api_key = os.getenv("QDRANT_API_KEY")
    if _qdrant_api_key:
        QDRANT_CONFIG["api_key"] = _qdrant_api_key

# Client Qdrant (synchrone, compatible avec async via threads)
qdrant_client = QdrantClient(**QDRANT_CONFIG)

# Contient les resource_id (table value) dont le champ extracted_text contient un texte valide et vérifié,
# avec un nombre minimum d'artefacts
VALID_TEXT_RESOURCE_ID = [317, 116723, 116789, 116805, 116729, 116806, 116781, 116737, 116732, 116719, 116721,
                          116725, 116735, 116734, 116782, 76715, 116727, 116787, 116738, 116795]
#VALID_TEXT_RESOURCE_ID = [116738, 116782]

# Propriétés (table `property`) retenues pour l'indexation RAG des métadonnées d'un document.
# Clé : property_id ; valeur : (local_name, label français utilisé dans la chaîne de métadonnées).
# L'ordre définit l'ordre d'affichage des lignes dans la chaîne construite par
# app/indexing/services.py::build_metadata_string.
# Sont volontairement exclues : extracted_text (214) et text (185) (contenu, pas métadonnées),
# format/extent/numPages/identifier/isbn/doi/uri (techniques), rights/license/accessRights (juridiques),
# relation et dérivées (références vers d'autres resources), tag/theme/category (219-221, redondantes avec subject).
METADATA_PROPERTIES = {
    1: ("title", "Titre"),
    117: ("shortTitle", "Titre court"),
    17: ("alternative", "Titre alternatif"),
    2: ("creator", "Auteur"),
    6: ("contributor", "Contributeur"),
    66: ("editor", "Éditeur scientifique"),
    85: ("translator", "Traducteur"),
    94: ("edition", "Édition"),
    7: ("date", "Date"),
    8: ("type", "Type"),
    12: ("language", "Langue"),
    5: ("publisher", "Éditeur"),
    16: ("audience", "Audience"),
    46: ("educationLevel", "Niveau éducatif"),
    40: ("spatial", "Couverture spatiale"),
    41: ("temporal", "Couverture temporelle"),
    260: ("location", "Lieu"),
    3: ("subject", "Mot-clé"),
    19: ("abstract", "Résumé"),
    4: ("description", "Description"),
}

# Local_name des propriétés fusionnées sur une même ligne "Auteurs" de la chaîne de métadonnées.
METADATA_AUTHORS_FIELDS = ("creator", "contributor", "editor")

# Pool de connexions à la base de données MySQL
_DB_POOL = None
_DB_POOL_LOOP = None


class _CompletedAwaitable:
    def __await__(self):
        return iter(())


class _AwaitableACM:
    __slots__ = ("_coro", "_obj")

    def __init__(self, coro):
        self._coro = coro
        self._obj = None

    def __await__(self):
        return self._coro.__await__()

    async def __aenter__(self):
        self._obj = await self._coro
        return self._obj

    async def __aexit__(self, *exc):
        return await self._obj.__aexit__(*exc)


class _PooledConnection:
    __slots__ = ("_conn", "_pool", "_released", "_finalizer", "__weakref__")

    def __init__(self, conn, pool):
        self._conn = conn
        self._pool = pool
        self._released = False
        self._finalizer = weakref.finalize(self, _PooledConnection._cleanup, pool, conn)

    @staticmethod
    def _cleanup(pool, conn):
        if not conn.closed:
            pool.release(conn)

    def _release(self):
        if not self._released:
            self._released = True
            self._finalizer.detach()
            conn, pool = self._conn, self._pool
            if not conn.closed:
                pool.release(conn)

    async def execute_script(self, sql: str) -> None:
        """Exécute un script SQL multi-instructions (DDL, etc.)."""
        async with self._conn.cursor() as cursor:
            await cursor.execute(sql)
            while await cursor.nextset():
                pass
        await self._conn.commit()

    def __getattr__(self, name):
        attr = getattr(self._conn, name)
        if asyncio.iscoroutinefunction(attr):
            def wrapper(*args, **kwargs):
                return _AwaitableACM(attr(*args, **kwargs))
            return wrapper
        return attr

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._release()
        return False

    def close(self):
        self._release()
        return _CompletedAwaitable()


async def _get_db_pool():
    global _DB_POOL, _DB_POOL_LOOP
    loop = asyncio.get_running_loop()
    if _DB_POOL is None or _DB_POOL.closed or _DB_POOL_LOOP is not loop:
        if _DB_POOL is not None and not _DB_POOL.closed:
            _DB_POOL.terminate()
        _DB_POOL = await aiomysql.create_pool(
            **DB_CONFIG, minsize=1, maxsize=20, pool_recycle=3600
        )
        _DB_POOL_LOOP = loop
    return _DB_POOL


async def get_db_connection():
    if os.getenv("DB_BACKEND", "mysql").lower() == "postgres":
        from database import postgres as _pg
        return await _pg.get_db_connection()
    pool = await _get_db_pool()
    conn = await pool.acquire()
    return _PooledConnection(conn, pool)


# ============================================================================
# FONCTIONS QDRANT POUR LES EMBEDDINGS
# ============================================================================

async def ensure_qdrant_collection(model_name: str, vector_size: int):
    """Crée une collection Qdrant si elle n'existe pas."""
    try:
        qdrant_client.get_collection(model_name)
    except:
        qdrant_client.create_collection(
            collection_name=model_name,
            vectors_config=models.VectorParams(
                size=vector_size, 
                distance=models.Distance.COSINE
            )
        )


async def insert_chunk_embedding_qdrant(
    chunk_id: str, 
    document_id: str, 
    model_name: str, 
    embedding: list,
    content: str = None, 
    num_page: int = None, 
    position_in_page: int = None,
    token_count: int = None, 
    metadata: dict = None,
    collection_name: str = None,
    strategy_id: int = None
):
    """Insère un embedding pour un chunk dans Qdrant.

    Le champ `strategy_id` (optionnel) est stocké dans le payload afin de
    pouvoir filtrer la récupération par stratégie de chunking.

    Returns:
        Le résultat de l'upsert (UpsertResult du client Qdrant)
    """
    # Utiliser collection_name si fourni, sinon model_name
    final_collection_name = collection_name or model_name
    await ensure_qdrant_collection(final_collection_name, len(embedding))
    print(f"Collection {final_collection_name} vérifiée.")
    # Préparer le payload
    payload = {
        "chunk_id": chunk_id,
        "document_id": document_id,
        "model_name": model_name,
    }
    if strategy_id is not None: payload["strategy_id"] = strategy_id
    if content: payload["content"] = content
    if num_page is not None: payload["num_page"] = num_page
    if position_in_page is not None: payload["position_in_page"] = position_in_page
    if token_count is not None: payload["token_count"] = token_count
    if metadata: payload["metadata"] = metadata
    
    # Insérer le point et retourner le résultat
    return qdrant_client.upsert(
        collection_name=final_collection_name,
        points=[
            models.PointStruct(
                id=str(chunk_id),
                vector=embedding,
                payload=payload
            )
        ]
    )


async def insert_metadata_embedding_qdrant(
    resource_id: int,
    model_name: str,
    embedding: list,
    content: str = None,
    collection_name: str = None
):
    """Insère l'embedding des métadonnées d'un document dans Qdrant.

    L'ID du point est un UUID déterministe (uuid5) dérivé du resource_id,
    car Qdrant n'accepte que des entiers non signés ou des UUID comme ID de point.

    Returns:
        Le résultat de l'upsert (UpsertResult du client Qdrant)
    """
    final_collection_name = collection_name or model_name
    await ensure_qdrant_collection(final_collection_name, len(embedding))
    print(f"Collection {final_collection_name} vérifiée.")

    document_id = f"metadata-{resource_id}"
    point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, document_id))

    payload = {
        "document_id": document_id,
        "model_name": model_name,
        "source": "metadata",
        "resource_id": resource_id,
    }
    if content: payload["content"] = content

    return qdrant_client.upsert(
        collection_name=final_collection_name,
        points=[
            models.PointStruct(
                id=point_id,
                vector=embedding,
                payload=payload
            )
        ]
    )


def metadata_point_id(resource_id: int) -> str:
    """
    ID de point Qdrant déterministe pour l'embedding des métadonnées d'un document.
    Un même resource_id produit toujours le même UUID (uuid5), ce qui rend les
    ré-indexations idempotentes (upsert sans doublon).
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"metadata-{resource_id}"))


async def insert_metadata_embeddings_batch_qdrant(
    resource_ids: list,
    model_name: str,
    embeddings: list,
    contents: list,
    collection_name: str = None,
):
    """
    Insère en une seule requête les embeddings des métadonnées de plusieurs documents.

    Args:
        resource_ids: Liste des resource_id (même ordre que embeddings/contents)
        model_name: Nom du modèle d'embedding
        embeddings: Liste des vecteurs
        contents: Liste des chaînes de métadonnées correspondantes
        collection_name: Nom de la collection Qdrant (défaut: model_name)

    Returns:
        Le résultat de l'upsert (UpsertResult du client Qdrant)
    """
    final_collection_name = collection_name or model_name

    points = []
    for resource_id, embedding, content in zip(resource_ids, embeddings, contents):
        points.append(
            models.PointStruct(
                id=metadata_point_id(resource_id),
                vector=embedding,
                payload={
                    "document_id": f"metadata-{resource_id}",
                    "model_name": model_name,
                    "source": "metadata",
                    "resource_id": resource_id,
                    "content": content,
                },
            )
        )

    return qdrant_client.upsert(
        collection_name=final_collection_name,
        points=points,
    )


async def insert_chunk_embeddings_batch_qdrant(embeddings_batch: list):
    """
    Insertion par batch d'embeddings dans Qdrant.
    
    Args:
        embeddings_batch: Liste de dicts avec keys:
            chunk_id, document_id, model_name, embedding, content, 
            num_page, position_in_page, token_count, metadata
    """
    # Grouper par model_name
    by_model = {}
    for item in embeddings_batch:
        model = item["model_name"]
        if model not in by_model:
            by_model[model] = []
        by_model[model].append(item)
    
    # Traiter chaque modèle
    for model_name, items in by_model.items():
        await ensure_qdrant_collection(model_name, len(items[0]["embedding"]))
        
        points = []
        for item in items:
            payload = {
                "chunk_id": item["chunk_id"],
                "document_id": item["document_id"],
                "model_name": model_name,
            }
            if item.get("strategy_id") is not None:
                payload["strategy_id"] = item["strategy_id"]
            if "content" in item and item["content"]:
                payload["content"] = item["content"]
            if "num_page" in item and item["num_page"] is not None: 
                payload["num_page"] = item["num_page"]
            if "position_in_page" in item and item["position_in_page"] is not None:
                payload["position_in_page"] = item["position_in_page"]
            if "token_count" in item and item["token_count"] is not None:
                payload["token_count"] = item["token_count"]
            if "metadata" in item and item["metadata"]:
                payload["metadata"] = item["metadata"]
            
            points.append(models.PointStruct(
                id=str(item["chunk_id"]),
                vector=item["embedding"],
                payload=payload
            ))
        
        qdrant_client.upsert(
            collection_name=model_name,
            points=points,
            wait=True
        )


async def get_top_k_similar_chunks_qdrant(
    embedding: list,
    collection_name: str,
    k: int = 3,
    specified_document_id: int = None,
    chunking_strategy_id: int = None,
    with_payload: bool = True,
    with_vectors: bool = False
) -> list:
    """
    Récupère les k chunks les plus similaires à un embedding donné.

    Args:
        embedding: Embedding de référence sous forme de liste
        collection_name: Nom de la collection Qdrant
        k: Nombre de résultats à retourner
        specified_document_id: Filtre optionnel par document_id
        chunking_strategy_id: Filtre optionnel par stratégie de chunking
            (champ "strategy_id" du payload Qdrant). Permet de ne récupérer
            que les chunks découpés selon une stratégie donnée.

    Returns:
        Liste de dicts avec chunk_id, document_id, content, metadata, similarity
    """
    import asyncio
    try:
        from chunking_strategies import build_strategy_filter_qdrant
    except ImportError:
        from app.chunking_strategies import build_strategy_filter_qdrant
    print("get_top_k_similar_chunks_qdrant")
    # Filtres optionnels (document et/ou stratégie de chunking), combinés en "must"
    must_conditions = []
    if specified_document_id:
        must_conditions.append(
            models.FieldCondition(
                key="document_id",
                match=models.MatchValue(value=specified_document_id)
            )
        )
    strategy_filter = build_strategy_filter_qdrant(
        [chunking_strategy_id] if chunking_strategy_id is not None else None
    )
    if strategy_filter is not None:
        must_conditions.extend(strategy_filter.must)
    query_filter = models.Filter(must=must_conditions) if must_conditions else None

    # Exécuter la recherche de manière asynchrone
    # (qdrant_client.search est bloquant, donc on l'exécute dans un thread)
    results = await asyncio.to_thread(
        qdrant_client.query_points,
        collection_name=collection_name,
        query=embedding,
        limit=k,
        query_filter=query_filter,
        with_payload=with_payload,
        with_vectors=with_vectors
    )
    results = results.points

    # Formater les résultats
    return [
        {
            "chunk_id": point.payload.get("chunk_id"),
            "document_id": point.payload.get("document_id"),
            "strategy_id": point.payload.get("strategy_id"),
            "content": point.payload.get("content"),
            "num_page": point.payload.get("num_page"),
            "position_in_page": point.payload.get("position_in_page"),
            "token_count": point.payload.get("token_count"),
            "metadata": point.payload.get("metadata"),
            "similarity": point.score,
            "embedding": point.vector
        }
        for point in results
    ]


async def get_chunk_embeddings_with_metadata_qdrant(
    collection_name: str,
    document_id: str = None,
    limit: int = None
) -> list:
    """
    Récupère les chunks avec leurs embeddings et métadonnées depuis Qdrant.
    
    Args:
        collection_name: Nom de la collection Qdrant
        document_id: Filtre optionnel par document
        limit: Limite du nombre de résultats
        
    Returns:
        Liste de dicts avec toutes les informations des chunks et leurs embeddings
    """
    # Filtre par document si spécifié
    query_filter = None
    if document_id:
        query_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="document_id",
                    match=models.MatchValue(value=document_id)
                )
            ]
        )
    
    # Récupérer tous les points (ou limité)
    points, _ = qdrant_client.scroll(
        collection_name=collection_name,
        query_filter=query_filter,
        limit=limit,
        with_payload=True,
        with_vectors=True
    )
    
    return [
        {
            "chunk_id": p.id,
            "document_id": p.payload.get("document_id"),
            "embedding": p.vector,
            "content": p.payload.get("content"),
            "num_page": p.payload.get("num_page"),
            "position_in_page": p.payload.get("position_in_page"),
            "token_count": p.payload.get("token_count"),
            "metadata": p.payload.get("metadata")
        }
        for p in points
    ]


# ============================================================================
# FONCTIONS MySQL POUR LES DONNÉES RELATIONNELLES
# ============================================================================
# Fonction pour insérer une stratégie de chunking
async def insert_chunking_strategy(conn, name, description, method, chunk_size, overlap):
    async with conn.cursor() as cur:
        # Vérifier si une stratégie avec les mêmes paramètres existe déjà
        await cur.execute(
            """
            SELECT strategy_id
            FROM chunking_strategies
            WHERE method = %s
              AND chunk_size = %s
              AND overlap = %s
            """,
            (method, chunk_size, overlap),
        )
        result = await cur.fetchone()
        if result:
            return result[0]  # Retourner l'ID de la stratégie existante

        # Sinon, insérer la nouvelle stratégie
        await cur.execute(
            """
            INSERT INTO chunking_strategies (name, description, method, chunk_size, overlap)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (name, description, method, chunk_size, overlap),
        )
        # MySQL ne supporte pas RETURNING, utiliser LAST_INSERT_ID()
        return cur.lastrowid

# Fonction pour insérer un document dans text_documents
async def insert_text_document(conn, source_type: str, source_id: str, content: str) -> int:
    """
    Insère un document dans text_documents et retourne son id.
    Utilise INSERT IGNORE pour éviter les doublons.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT IGNORE INTO text_documents (source_type, source_id, content)
            VALUES (%s, %s, %s)
            """,
            (source_type, source_id, content)
        )
        if cur.rowcount > 0:
            return cur.lastrowid
        else:
            # Document existait déjà, retourner l'ID existant
            await cur.execute(
                "SELECT id FROM text_documents WHERE source_type = %s AND source_id = %s",
                (source_type, source_id)
            )
            result = await cur.fetchone()
            return result[0] if result else None


# Fonction pour récupérer ou créer une stratégie de chunking
async def get_or_create_chunking_strategy(
    conn, 
    name: str, 
    method: str, 
    chunk_size: int = None,
    char_size: int = None, 
    overlap: int = 0
) -> int:
    """
    Récupère ou crée une stratégie de chunking et retourne son id.
    """
    async with conn.cursor() as cur:
        # Vérifier si la stratégie existe déjà
        await cur.execute(
            """
            SELECT id FROM text_chunking_strategies
            WHERE name = %s AND method = %s AND chunk_size = %s AND overlap = %s
            """,
            (name, method, chunk_size, overlap)
        )
        result = await cur.fetchone()
        if result:
            return result[0]
        
        # Créer une nouvelle stratégie
        await cur.execute(
            """
            INSERT INTO text_chunking_strategies (name, description, method, chunk_size, char_size, overlap)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (name, f"{method}_chunk:{chunk_size}_overlap:{overlap}", method,
             chunk_size, char_size or chunk_size, overlap)
        )
        return cur.lastrowid


async def get_chunking_strategy(conn, strategy_id: int) -> Optional[Dict]:
    """
    Récupère une stratégie de chunking par son id.

    Returns:
        Dict avec id, name, description, method, chunk_size, char_size, overlap,
        created_at, ou None si elle n'existe pas.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, name, description, method, chunk_size, char_size, overlap, created_at
            FROM text_chunking_strategies
            WHERE id = %s
            """,
            (strategy_id,)
        )
        row = await cur.fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "name": row[1],
            "description": row[2],
            "method": row[3],
            "chunk_size": row[4],
            "char_size": row[5],
            "overlap": row[6],
            "created_at": str(row[7]) if row[7] is not None else None,
        }


async def list_chunking_strategies(conn, with_chunk_counts: bool = True) -> List[Dict]:
    """
    Liste toutes les stratégies de chunking définies, avec le nombre de
    chunks associés à chacune (si with_chunk_counts).

    Si le comptage via text_chunks échoue (table absente, etc.), on relance
    la requête sans la colonne chunks_count plutôt que d'échouer : la liste
    des stratégies doit rester disponible.

    Returns:
        Liste de dicts (id, name, description, method, chunk_size, char_size,
        overlap, created_at, chunks_count si with_chunk_counts).
    """
    base_query = """
        SELECT s.id, s.name, s.description, s.method, s.chunk_size, s.char_size, s.overlap, s.created_at
        FROM text_chunking_strategies s ORDER BY s.id ASC
    """
    query = base_query
    if with_chunk_counts:
        query = """
        SELECT s.id, s.name, s.description, s.method, s.chunk_size, s.char_size, s.overlap, s.created_at,
            (SELECT COUNT(*) FROM text_chunks tc WHERE tc.strategy_id = s.id) AS chunks_count
        FROM text_chunking_strategies s ORDER BY s.id ASC
        """

    async with conn.cursor() as cur:
        try:
            await cur.execute(query)
            rows = await cur.fetchall()
        except Exception:
            if not with_chunk_counts:
                raise
            # repli sans le comptage des chunks
            with_chunk_counts = False
            async with conn.cursor() as cur2:
                await cur2.execute(base_query)
                rows = await cur2.fetchall()
        strategies = []
        for row in rows:
            strategy = {
                "id": row[0],
                "name": row[1],
                "description": row[2],
                "method": row[3],
                "chunk_size": row[4],
                "char_size": row[5],
                "overlap": row[6],
                "created_at": str(row[7]) if row[7] is not None else None,
            }
            if with_chunk_counts:
                strategy["chunks_count"] = row[8]
            strategies.append(strategy)
        return strategies


async def get_question_ids_by_chunking_strategy(
    conn,
    question_ids: List[int],
    strategy_id: int,
) -> List[int]:
    """
    Filtre une liste d'ids de questions : ne garde que celles associées à au
    moins un chunk découpé avec la stratégie donnée (text_chunks.strategy_id).

    Args:
        conn: Connexion à la base de données.
        question_ids: Liste des ids de questions à filtrer.
        strategy_id: Id de la stratégie de chunking visée.

    Returns:
        La sous-liste des question_ids ayant un chunk de cette stratégie,
        dans l'ordre de question_ids.
    """
    if not question_ids:
        return []
    placeholders = ", ".join(["%s"] * len(question_ids))
    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            SELECT DISTINCT qc.question_id
            FROM text_question_chunks qc
            JOIN text_chunks c ON c.id = qc.chunk_id
            WHERE qc.question_id IN ({placeholders})
              AND c.strategy_id = %s
            """,
            tuple(question_ids) + (strategy_id,)
        )
        rows = await cur.fetchall()
    found = {row[0] for row in rows}
    return [qid for qid in question_ids if qid in found]


# Fonction pour insérer des chunks
async def insert_chunks(conn, chunks_data):
    """
    Insère des chunks dans text_chunks.
    
    chunks_data: Liste de tuples (id, document_id, strategy_id, content, 
                                  num_page, position_in_page, token_count, character_count)
    """
    async with conn.cursor() as cur:
        # Utiliser INSERT IGNORE pour éviter les doublons
        await cur.executemany(
            """
            INSERT IGNORE INTO text_chunks 
            (id, document_id, strategy_id, content, num_page, position_in_page, token_count, character_count)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            chunks_data,
        )

async def insert_embedding_model(conn, model_name, description, dimension):
    """
    Insère un modèle d'embedding dans la table `embedding_models` (MySQL).

    Args:
        conn: Connexion à la base de données MySQL.
        model_name (str): Nom unique du modèle (clé primaire).
        description (str): Description du modèle.
        dimension (int): Dimension des embeddings générés par ce modèle.

    Returns:
        bool: True si l'insertion a réussi, False si le modèle existait déjà.
    """
    async with conn.cursor() as cur:
        try:
            await cur.execute(
                """
                INSERT IGNORE INTO embedding_models (model_name, description, dimension)
                VALUES (%s, %s, %s)
                """,
                (model_name, description, dimension),
            )
            return cur.rowcount > 0  # Retourne True si une ligne a été insérée
        except Exception as e:
            print(f"Erreur lors de l'insertion du modèle {model_name}: {e}")
            return False

async def insert_session(
    conn,
    session_id: str,
    user_id: int,
    document_id: str,
    started_at: str = None,
    ended_at: str = None,
    is_active: bool = True
) -> bool:
    """
    Insère une nouvelle session dans la table `sessions`.

    Args:
        conn: Connexion à la base de données MySQL.
        session_id (str): Identifiant unique de la session (clé primaire).
        user_id (int): Identifiant de l'utilisateur associé à la session.
        document_id (str): Identifiant du document associé à la session.
        started_at (str, optionnel): Date de début de la session (format TIMESTAMP). Par défaut, NOW().
        ended_at (str, optionnel): Date de fin de la session (format TIMESTAMP). Par défaut, NULL.
        is_active (bool, optionnel): Indique si la session est active. Par défaut, True.

    Returns:
        bool: True si l'insertion a réussi, False si la session existait déjà ou en cas d'erreur.
    """
    async with conn.cursor() as cur:
        try:
            await cur.execute(
                """
                INSERT IGNORE INTO sessions (session_id, user_id, document_id, started_at, ended_at, is_active)
                VALUES (%s, %s, %s, COALESCE(%s, NOW()), %s, %s)
                """,
                (session_id, user_id, document_id, started_at, ended_at, is_active),
            )
            return cur.rowcount > 0
        except Exception as e:
            print(f"Erreur lors de l'insertion de la session {session_id}: {e}")
            return False

async def insert_session_answer(
    conn,
    session_id: str,
    question_id: int,
    question_text: str,
    answer_text: str,
    llm_comment: str = None,
    llm_rating: int = None,
    llm_model: str = None,
    message_type: str = None,
    answered_at: str = None
) -> bool:
    """
    Insère une réponse de session dans la table `session_answers`.

    Args:
        conn: Connexion à la base de données MySQL.
        session_id (str): Identifiant de la session associée.
        question_id (int): Identifiant de la question associée.
        question_text (str): Texte de la question.
        answer_text (str): Texte de la réponse.
        llm_comment (str, optionnel): Commentaire du LLM.
        llm_rating (int, optionnel): Note attribuée par le LLM.
        llm_model (str, optionnel): Modèle LLM utilisé (ex: "mistral-tiny").
        message_type (str, optionnel): Type de message (ex: "réponse", "demande_renseignement").
        answered_at (str, optionnel): Date de la réponse (format TIMESTAMP). Par défaut, NOW().

    Returns:
        bool: True si l'insertion a réussi, False en cas d'erreur.
    """
    async with conn.cursor() as cur:
        try:
            await cur.execute(
                """
                INSERT INTO session_answers (
                    session_id, question_id, question_text, answer_text,
                    llm_comment, llm_rating, llm_model, message_type, answered_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()))
                """,
                (
                    session_id, question_id, question_text, answer_text,
                    llm_comment, llm_rating, llm_model, message_type, answered_at
                ),
            )
            return cur.rowcount > 0
        except Exception as e:
            print(f"Erreur lors de l'insertion de la réponse pour la session {session_id}: {e}")
            return False

async def get_resource_basic_metadata(conn, resource_id):
    """
    Retourne un Dict contenant le titre (1), l'auteur (2), la date (7) d'un resource à partir
    de son id.
    Note: dans la BDD M3C, un resource contient le titre, et d'autres informations.
    Les métadonnées d'un resource sont contenues dans la table value, et dans cette table, on attribue
    à chaque id de property une valeur correspondante.
    Exemple: dans property, les id 1 et 2 sont respectivement "title" et "author"
    Pour récupérer le titre et l'auteur de la resource_id 116738, on ira chercher dans value
    les lignes avec property_id à 1 et 2.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
                          SELECT MAX(CASE WHEN v.property_id = 1 THEN v.value END) as title,
                                 MAX(CASE WHEN v.property_id = 2 THEN v.value END) as creator,
                                 MAX(CASE WHEN v.property_id = 7 THEN v.value END) as date
                          FROM value v
                          WHERE v.resource_id = %s""", (resource_id,))

        result = await cur.fetchone()

        if not result:
            return {"title": None, "creator": None, "created_at": None}

        return {
            "title": result[0],
            "creator": result[1],
            "created_at": result[2]
        }


async def get_all_document_ids(conn):
    """
    Retourne les resource_id de TOUS les documents présents en BDD, c'est-à-dire
    tous les items possédant au moins une valeur publique dans la table `value`.

    Returns:
        Liste triée des resource_id
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT DISTINCT resource_id FROM value WHERE is_public = 1 ORDER BY resource_id"
        )
        rows = await cur.fetchall()
        return [row[0] for row in rows]


async def get_resource_full_metadata(conn, resource_id):
    """
    Récupère les métadonnées d'un resource utilisées pour l'indexation RAG.

    Sélectionne, dans la table `value`, toutes les lignes publiques (is_public = 1)
    dont le property_id appartient à METADATA_PROPERTIES. Chaque propriété est
    potentiellement multi-valuée : le dict retourné associe donc à chaque
    local_name la LISTE des valeurs trouvées (triées par id croissant).

    Pour l'instant, seules les valeurs de type `literal` (texte dans la colonne
    `value`) sont prises en compte. Les valeurs de type `resource`
    (value_resource_id pointant vers un autre item) et `uri` sont ignorées.

    Args:
        conn: Connexion à la base de données
        resource_id: L'ID de la ressource

    Returns:
        Dict {local_name: [valeurs]} ; les propriétés absentes sont omises.
    """
    property_ids = list(METADATA_PROPERTIES.keys())
    placeholders = ", ".join(["%s"] * len(property_ids))

    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            SELECT v.property_id, v.value
            FROM value v
            WHERE v.resource_id = %s
              AND v.is_public = 1
              AND v.property_id IN ({placeholders})
            ORDER BY v.id
            """,
            (resource_id, *property_ids),
        )
        rows = await cur.fetchall()

    metadata = {}
    for property_id, value in rows:
        if value is None:
            continue
        local_name = METADATA_PROPERTIES[property_id][0]
        metadata.setdefault(local_name, []).append(value)

    return metadata


async def get_resource_values(conn, resource_id):
    """
    Recupere TOUTES les valeurs (table `value`) d'un resource, jointes a la table
    `property` pour obtenir le local_name et le label de chaque propriete.

    C'est la requete de base de la page d'affichage d'un document :
    `SELECT ... FROM value v JOIN property p ON p.id = v.property_id
     WHERE v.resource_id = <id>`.

    Args:
        conn: Connexion a la base de donnees
        resource_id: L'ID de la ressource (item)

    Returns:
        Liste de dicts {id, property_id, local_name, label, type, value, uri,
        lang, value_resource_id}, triee par id croissant. Vide si le resource
        n'a aucune valeur.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT v.id, v.property_id, p.local_name, p.label,
                   v.type, v.value, v.uri, v.lang, v.value_resource_id
            FROM value v
            LEFT JOIN property p ON p.id = v.property_id
            WHERE v.resource_id = %s
            ORDER BY v.id
            """,
            (resource_id,),
        )
        rows = await cur.fetchall()

    return [
        {
            "id": row[0],
            "property_id": row[1],
            "local_name": row[2],
            "label": row[3],
            "type": row[4],
            "value": row[5],
            "uri": row[6],
            "lang": row[7],
            "value_resource_id": row[8],
        }
        for row in rows
    ]


async def get_resource_pdf_media(conn, resource_id):
    """
    Recupere le media PDF associe a un resource (table `media`, item_id = resource_id).

    Args:
        conn: Connexion a la base de donnees
        resource_id: L'ID de la ressource (utilise comme item_id)

    Returns:
        Dict {storage_id, extension} ou None si le resource n'a pas de PDF.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT storage_id, extension
            FROM media
            WHERE item_id = %s AND LOWER(extension) = 'pdf'
            ORDER BY id
            LIMIT 1
            """,
            (resource_id,),
        )
        row = await cur.fetchone()

    if row:
        return {"storage_id": row[0], "extension": row[1]}
    return None


from typing import Dict, List, Optional

async def get_question_by_id(
    conn,
    question_id: int,
    include_answers: bool = True,
) -> Optional[Dict]:
    """
    Récupère une question par son ID, avec éventuellement ses réponses.

    Args:
        conn: Connexion à la base de données asyncpg.
        question_id (int): L'identifiant de la question.
        include_answers (bool): Si True, inclut les réponses associées.

    Returns:
        Optional[Dict]: Dictionnaire représentant la question et ses réponses, ou None si non trouvée.
    """
    async with conn.cursor() as cur:
        # Récupérer la question
        await cur.execute("""
            SELECT q.question_id, q.content, q.status, q.difficulty_level, q.created_by, q.validated_by
            FROM text_questions q
            WHERE q.question_id = %s
        """, (question_id,))
        result = await cur.fetchone()

        if not result:
            return None

        question_id, content, status, difficulty_level, created_by, validated_by = result
        question = {
            "question_id": question_id,
            "content": content,
            "status": status,
            "difficulty_level": difficulty_level,
            "created_by": created_by,
            "validated_by": validated_by,
            "answers": []
        }

        if include_answers:
            async with conn.cursor() as cur:
                await cur.execute("""
                    SELECT answer_id, content, is_correct, created_by
                    FROM text_question_answers
                    WHERE question_id = %s
                """, (question_id,))
            answer_rows = await cur.fetchall()

            for answer_row in answer_rows:
                answer_id, answer_content, is_correct, answer_created_by = answer_row
                question["answers"].append({
                    "answer_id": answer_id,
                    "content": answer_content,
                    "is_correct": is_correct,
                    "created_by": answer_created_by
                })

        return question

async def get_questions_by_ids(
    question_ids: List[str],
    conn,
    include_answers: bool = True,
) -> List[Dict]:
    """
    Récupère les questions correspondant à une liste d'IDs, avec éventuellement leurs réponses.

    Args:
        question_ids: Liste des IDs des questions à récupérer.
        conn: Connexion à la base de données asyncpg.
        include_answers: Si True, inclut les réponses associées.

    Returns:
        Liste de dictionnaires représentant les questions et leurs réponses.
    """
    if not question_ids:
        return []

    query = f"""
        SELECT q.question_id, q.content, q.status, q.difficulty_level, q.created_by, q.validated_by
        FROM text_questions q
        WHERE q.question_id = %s
    """
    question_rows = []
    async with conn.cursor() as cur:
        for question_id in question_ids:
            await cur.execute(query, (question_id))
            qst = await cur.fetchone()
            question_rows.append(qst)

    questions = []
    for row in question_rows:
        question_id, content, status, difficulty_level, created_by, validated_by = row
        question = {
            "question_id": question_id,
            "content": content,
            "status": status,
            "difficulty_level": difficulty_level,
            "created_by": created_by,
            "validated_by": validated_by,
            "answers": []
        }

        if include_answers:
            async with conn.cursor() as cur:
                await cur.execute("""
                    SELECT answer_id, content, is_correct, created_by
                    FROM text_question_answers
                    WHERE question_id = %s
                """, (question_id,))
            answer_rows = await cur.fetchall()

            for answer_row in answer_rows:
                answer_id, answer_content, is_correct, answer_created_by = answer_row
                question["answers"].append({
                    "answer_id": answer_id,
                    "content": answer_content,
                    "is_correct": is_correct,
                    "created_by": answer_created_by
                })

        questions.append(question)

    return questions

async def get_chunk_by_id(chunk_id: int, conn) -> dict:
    """
    Récupère le chunk correspondant à l'id donné.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
                          SELECT c.chunk_id, c.content, c.num_page, c.position_in_page, c.metadata
                          FROM chunks c
                          WHERE c.chunk_id = %s
                          ORDER BY 'num_page' ASC 
                          """, (chunk_id,))
        row = await cur.fetchone()
        return {"chunk_id": row[0],
                 "content": row[1],
                 "num_page": row[2],
                 "position_in_page": row[3],
                 "metadata": row[4]}


async def get_all_text_chunks(
    conn,
    document_id: Optional[int],
    chunking_strategy_id: Optional[int] = None,
) -> List[Dict]:
    """
    Récupère les chunks (text_chunks), éventuellement filtrés par document
    et/ou par stratégie de chunking. Chaque chunk inclut les informations de
    sa stratégie (strategy_id, strategy_name, strategy_method, chunk_size, overlap).
    """
    where_clauses = []
    params: list = []
    if document_id is not None:
        where_clauses.append("tc.document_id = %s")
        params.append(document_id)
    if chunking_strategy_id is not None:
        where_clauses.append("tc.strategy_id = %s")
        params.append(chunking_strategy_id)

    query = """
        SELECT tc.id, tc.content, tc.num_page, tc.position_in_page, tc.character_count,
               tc.token_count, tc.document_id, tc.strategy_id,
               s.name, s.method, s.chunk_size, s.overlap
        FROM text_chunks tc
        LEFT JOIN text_chunking_strategies s ON s.id = tc.strategy_id
    """
    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)
    query += " ORDER BY tc.document_id ASC, tc.num_page ASC, tc.position_in_page ASC"

    async with conn.cursor() as cur:
        await cur.execute(query, tuple(params))
        rows = await cur.fetchall()
        return [{
            "id": row[0],
            "content": row[1],
            "num_page": row[2],
            "position_in_page": row[3],
            "character_count": row[4],
            "token_count": row[5],
            "document_id": row[6],
            "strategy_id": row[7],
            "strategy_name": row[8],
            "strategy_method": row[9],
            "strategy_chunk_size": row[10],
            "strategy_overlap": row[11]} for row in rows]

async def get_chunks_for_document(
    document_id: int,
    conn,
    chunking_strategy_id: int = 1
):
    """Récupère tous les chunks d'un document depuis la base de données.
    Filtre par chunking_strategy_id si fourni.
    Valeurs correspondantes de chunking_strategy_id :
    1 - découpage en chunks de 2700 caractères et overlap de 400 caractères
    """
    print("get_chunks")
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT id, content, num_page, position_in_page, character_count, token_count, strategy_id
            FROM text_chunks
            WHERE document_id = %s AND strategy_id = %s
        """, (document_id, chunking_strategy_id))

        rows = await cur.fetchall()
        return [{
            "id": row[0],
            "content": row[1],
            "num_page": row[2],
            "position_in_page": row[3],
            "character_count": row[4],
            "token_count": row[5],
            "strategy_id": row[6]} for row in rows]

async def get_chunk_by_id(conn, chunk_id: str) -> Optional[Dict]:
    """
    Récupère un chunk spécifique par son ID.
    
    Args:
        conn: Connexion à la base de données
        chunk_id: L'ID du chunk à récupérer
        
    Returns:
        Dictionnaire avec les informations du chunk ou None si non trouvé
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT tc.id, tc.content, tc.num_page, tc.position_in_page, tc.document_id,
                   tc.character_count, tc.token_count, tc.strategy_id,
                   s.name, s.method, s.chunk_size, s.overlap
            FROM text_chunks tc
            LEFT JOIN text_chunking_strategies s ON s.id = tc.strategy_id
            WHERE tc.id = %s
            LIMIT 1
        """, (chunk_id,))
        row = await cur.fetchone()
        if row:
            return {
                "id": row[0],
                "content": row[1],
                "num_page": row[2],
                "position_in_page": row[3],
                "document_id": row[4],
                "character_count": row[5],
                "token_count": row[6],
                "strategy_id": row[7],
                "strategy_name": row[8],
                "strategy_method": row[9],
                "strategy_chunk_size": row[10],
                "strategy_overlap": row[11]
            }
        return None


async def get_chunks_by_question_id(question_id: int, conn):
    """
    Récupère les chunks associés à une question via la table question_chunks.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT qc.chunk_id, c.content, c.num_page, c.position_in_page
            FROM text_question_chunks qc
            JOIN text_chunks c ON c.chunk_id = qc.chunk_id
            WHERE qc.question_id = %s""", (question_id,))
        rows = await cur.fetchall()
        return [{"chunk_id": row[0],
                 "content": row[1],
                 "num_page": row[2],
                 "position_in_page": row[3],
                 "question_id": question_id} for row in rows]


async def get_chunks_by_question_ids(
    question_ids: List[int],
    conn,
) -> List[List[Dict]]:
    """
    Récupère les chunks associés à une liste de questions.
    Retourne une liste de listes, où chaque sous-liste contient les chunks d'une question.

    Args:
        question_ids: Liste des IDs des questions.
        conn: Connexion à la base de données asyncpg.

    Returns:
        Liste de listes de dictionnaires, chaque sous-liste représentant les chunks d'une question.
    """
    if not question_ids:
        return []

    placeholders = ", ".join(["%s"] * len(question_ids))
    query = f"""
        SELECT qc.question_id, qc.chunk_id, c.content, c.num_page, c.position_in_page,
               c.strategy_id, s.name
        FROM text_question_chunks qc
        JOIN text_chunks c ON c.id = qc.chunk_id
        LEFT JOIN text_chunking_strategies s ON s.id = c.strategy_id
        WHERE qc.question_id IN ({placeholders})
    """

    async with conn.cursor() as cur:
        await cur.execute(query, tuple(question_ids))
        rows = await cur.fetchall()
    print(rows)
    # Regrouper les chunks par question_id
    chunks_by_question = {}
    for row in rows:
        question_id, chunk_id, content, num_page, position_in_page, strategy_id, strategy_name = row
        if question_id not in chunks_by_question:
            chunks_by_question[question_id] = []
        chunks_by_question[question_id].append({
            "chunk_id": chunk_id,
            "content": content,
            "num_page": num_page,
            "position_in_page": position_in_page,
            "question_id": question_id,
            "strategy_id": strategy_id,
            "strategy_name": strategy_name
        })

    # Retourner les chunks dans l'ordre des question_ids demandées
    return [chunks_by_question.get(qid, []) for qid in question_ids]


# NOTE: Les fonctions suivantes sont OBSOLÈTES et remplacées par Qdrant
# Utiliser à la place: get_top_k_similar_chunks_qdrant()

# async def get_top_k_similar_chunks_cossim(conn, embedding, model_name, k, specified_document_id):
#     """OBSOLÈTE - Utiliser get_top_k_similar_chunks_qdrant()"""
#     pass

# async def get_top_k_similar_chunks_cossim_python(conn, embedding, model_name, k):
    """
    Récupère les k meilleurs documents en fonction de la similarité cosinus avec un embedding donné.
    La comparaison est effectuée directement sur Python et non par Postgres.
    Args:
        conn: Connexion à la base de données MySQL.
        embedding (list): Embedding de référence sous forme de liste.
        model_name (str): Nom du modèle d'embedding utilisé.
        k (int): Nombre de documents similaires à retourner.

    Returns:
        list: Liste des k meilleurs documents avec leur score de similarité.
    """
    pass  # OBSOLÈTE - Utiliser get_top_k_similar_chunks_qdrant()


async def save_question_to_db(
    question: str,
    answers: List[str],
    chunk_id: str,
    conn,
    difficulty_level: int = 3,
    model: str = '',
) -> int:
    """Enregistre une question, ses réponses et son lien au chunk dans la base de données.

    Returns:
        int: L'identifiant de la question insérée (question_id).
    """
    async with conn.cursor() as cur:
        # 1. Insérer la question
        await cur.execute("""
            INSERT INTO text_questions (content, status, difficulty_level, created_by, validated_by)
            VALUES (%s, %s, %s, %s, %s)
        """, (question, "generated", difficulty_level, None, None))
        question_id = cur.lastrowid

        # 2. Lier la question au chunk
        await cur.execute("""
            INSERT INTO text_question_chunks (question_id, chunk_id)
            VALUES (%s, %s)
        """, (question_id, chunk_id))

        # 3. Insérer TOUTES les réponses
        for answer in answers:
            await cur.execute("""
                INSERT INTO text_question_answers (question_id, content, is_correct, created_by)
                VALUES (%s, %s, %s, %s)
            """, (question_id, answer, True, None))

        # 4. Indexer la question dans Qdrant avec sa première réponse comme réponse principale
        if answers:
            await index_question_in_qdrant(
                question_id=question_id,
                content=question,
                main_answer=answers[0] if answers else None
            )

        await conn.commit()
        return question_id


async def insert_answer_facts(
    answer_id: int,
    facts: List[Dict],
    conn,
    model: Optional[str] = None,
) -> List[int]:
    """
    Insère les affirmations (faits) d'une réponse de référence dans la table text_answer_facts.

    Args:
        answer_id (int): L'identifiant de la réponse dans text_question_answers.
        facts (List[Dict]): Liste des affirmations constituant la réponse, dans l'ordre.
            Chaque fait est un dict avec les clés "content" (str) et "importance"
            ("essential" ou "optional", défaut: "essential").
        conn: Connexion à la base de données.
        model (Optional[str]): Modèle ayant généré l'extraction des faits.

    Returns:
        List[int]: Les fact_id insérés, dans l'ordre des affirmations.
    """
    fact_ids = []
    async with conn.cursor() as cur:
        for position, fact in enumerate(facts):
            content = fact["content"] if isinstance(fact, dict) else fact
            importance = (fact.get("importance", "essential") if isinstance(fact, dict)
                          else "essential")
            await cur.execute("""
                INSERT INTO text_answer_facts (answer_id, content, position, importance, model)
                VALUES (%s, %s, %s, %s, %s)
            """, (answer_id, content, position, importance, model))
            fact_ids.append(cur.lastrowid)
        await conn.commit()
    return fact_ids


async def delete_answer_facts(
    answer_id: int,
    conn,
) -> int:
    """
    Supprime les affirmations associées à une réponse de référence.

    Args:
        answer_id (int): L'identifiant de la réponse dans text_question_answers.
        conn: Connexion à la base de données.

    Returns:
        int: Le nombre d'affirmations supprimées.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            DELETE FROM text_answer_facts WHERE answer_id = %s
        """, (answer_id,))
        deleted = cur.rowcount
        await conn.commit()
    return deleted


async def update_answer_fact_importance(
    fact_id: int,
    importance: str,
    conn,
) -> bool:
    """
    Met à jour l'importance d'une affirmation (fait) de réponse.

    Args:
        fact_id (int): Identifiant de l'affirmation dans text_answer_facts.
        importance (str): Nouvelle importance ("essential" ou "optional").
        conn: Connexion à la base de données.

    Returns:
        bool: True si l'affirmation a été mise à jour, False sinon.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            UPDATE text_answer_facts
            SET importance = %s
            WHERE fact_id = %s
        """, (importance, fact_id))
        updated = cur.rowcount > 0
        await conn.commit()
    return updated


async def update_answer_fact_content(
    fact_id: int,
    content: str,
    conn,
) -> bool:
    """
    Met à jour le contenu d'une affirmation (fait) de réponse.

    Args:
        fact_id (int): Identifiant de l'affirmation dans text_answer_facts.
        content (str): Nouveau contenu de l'affirmation.
        conn: Connexion à la base de données.

    Returns:
        bool: True si l'affirmation a été mise à jour, False sinon.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            UPDATE text_answer_facts
            SET content = %s
            WHERE fact_id = %s
        """, (content, fact_id))
        updated = cur.rowcount > 0
        await conn.commit()
    return updated


async def delete_answer_fact(
    fact_id: int,
    conn,
) -> bool:
    """
    Supprime une affirmation (fait) de réponse.

    Args:
        fact_id (int): Identifiant de l'affirmation dans text_answer_facts.
        conn: Connexion à la base de données.

    Returns:
        bool: True si l'affirmation a été supprimée, False sinon.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            DELETE FROM text_answer_facts WHERE fact_id = %s
        """, (fact_id,))
        deleted = cur.rowcount > 0
        await conn.commit()
    return deleted


async def get_facts_by_answer_ids(
    answer_ids: List[int],
    conn,
) -> Dict[int, List[Dict]]:
    """
    Récupère les affirmations associées à des réponses de référence.

    Args:
        answer_ids (List[int]): Identifiants des réponses dans text_question_answers.
        conn: Connexion à la base de données.

    Returns:
        Dict[int, List[Dict]]: Mapping answer_id -> liste de faits triés par position
        (champs: fact_id, content, position, importance, model).
    """
    if not answer_ids:
        return {}
    placeholders = ",".join(["%s"] * len(answer_ids))
    query = f"""
        SELECT answer_id, fact_id, content, position, importance, model
        FROM text_answer_facts
        WHERE answer_id IN ({placeholders})
        ORDER BY answer_id, position
    """
    async with conn.cursor() as cur:
        await cur.execute(query, tuple(answer_ids))
        rows = await cur.fetchall()

    facts_by_answer: Dict[int, List[Dict]] = {aid: [] for aid in answer_ids}
    for answer_id, fact_id, content, position, importance, model in rows:
        facts_by_answer[answer_id].append({
            "fact_id": fact_id,
            "content": content,
            "position": position,
            "importance": importance,
            "model": model,
        })
    return facts_by_answer


async def get_facts_by_question_ids(
    question_ids: List[int],
    conn,
) -> Dict[int, List[Dict]]:
    """
    Récupère les affirmations des réponses de référence d'un ensemble de questions.

    Args:
        question_ids (List[int]): Identifiants des questions.
        conn: Connexion à la base de données.

    Returns:
        Dict[int, List[Dict]]: Mapping question_id -> liste de faits de toutes
        les réponses de référence de la question, triés par (answer_id, position).
    """
    if not question_ids:
        return {}
    placeholders = ",".join(["%s"] * len(question_ids))
    query = f"""
        SELECT a.question_id, f.fact_id, f.answer_id, f.content, f.position, f.importance, f.model
        FROM text_answer_facts f
        JOIN text_question_answers a ON f.answer_id = a.answer_id
        WHERE a.question_id IN ({placeholders})
        ORDER BY a.question_id, f.answer_id, f.position
    """
    async with conn.cursor() as cur:
        await cur.execute(query, tuple(question_ids))
        rows = await cur.fetchall()

    facts_by_question: Dict[int, List[Dict]] = {qid: [] for qid in question_ids}
    for question_id, fact_id, answer_id, content, position, importance, model in rows:
        facts_by_question[question_id].append({
            "fact_id": fact_id,
            "answer_id": answer_id,
            "content": content,
            "position": position,
            "importance": importance,
            "model": model,
        })
    return facts_by_question


async def get_answers_without_facts(
    conn,
    document_id=None,
) -> List[Dict]:
    """
    Récupère toutes les réponses de référence qui n'ont pas encore de faits
    extraits dans text_answer_facts, avec les métadonnées de leur chunk.

    Args:
        conn: Connexion à la base de données.
        document_id: Filtre sur un document spécifique (optionnel).

    Returns:
        Liste de dicts {answer_id, content, question_id, chunk_id,
        document_id, num_page}.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT a.answer_id, a.content, q.question_id, qc.chunk_id,
                   c.document_id, c.num_page
            FROM text_question_answers a
            JOIN text_questions q ON q.question_id = a.question_id
            JOIN text_question_chunks qc ON qc.question_id = q.question_id
            JOIN text_chunks c ON c.id = qc.chunk_id
            LEFT JOIN text_answer_facts f ON f.answer_id = a.answer_id
            WHERE f.fact_id IS NULL
              AND (a.is_correct IS NULL OR a.is_correct = 1)
              AND (%s IS NULL OR c.document_id = %s)
            GROUP BY a.answer_id
        """, (document_id, document_id))
        rows = await cur.fetchall()
    return [{
        "answer_id": row[0],
        "content": row[1],
        "question_id": row[2],
        "chunk_id": row[3],
        "document_id": row[4],
        "num_page": row[5],
    } for row in rows]


async def get_answer_ids_with_facts(
    conn,
) -> set:
    """
    Récupère l'ensemble des answer_id disposant déjà de faits extraits.

    Args:
        conn: Connexion à la base de données.

    Returns:
        set: Ensemble des answer_id présents dans text_answer_facts.
    """
    async with conn.cursor() as cur:
        await cur.execute("SELECT DISTINCT answer_id FROM text_answer_facts")
        rows = await cur.fetchall()
    return {row[0] for row in rows}


async def get_questions_by_document_id(
    document_id: str,
    conn,
    include_answers: bool = True,
    status_filter: Optional[str] = None,
    difficulty_filter: Optional[int] = None,
    theme_filter: Optional[str] = None,
    nb_limit: Optional[int] = 0,
    chunking_strategy_id: Optional[int] = None,
) -> List[Dict]:
    """
    Récupère les questions associées à un document (via ses chunks).

    Args:
        document_id (str): L'identifiant du document.
        conn (asyncpg.Connection): Connexion à la base de données.
        include_answers (bool): Si True, inclut les réponses associées aux questions.
        status_filter (Optional[str]): Filtre les questions par statut (ex: "generated", "validated").
        difficulty_filter (Optional[int]): Filtre les questions par niveau de difficulté.
        theme_filter (Optional[str]): Filtre les questions par thème.
        nb_limit(Optional[int]): limite du nombre de questions retournées
        chunking_strategy_id (Optional[int]): ne garder que les questions associées à un
            chunk découpé avec cette stratégie de chunking.

    Returns:
        List[Dict]: Liste de dictionnaires représentant les questions et leurs réponses.
    """
    questions = []
    cur = await conn.cursor()

    # 1. Récupérer tous les chunk_ids pour ce document (éventuellement filtrés par stratégie)
    if chunking_strategy_id is not None:
        await cur.execute("""
            SELECT id FROM text_chunks WHERE document_id = %s AND strategy_id = %s
        """, (document_id, chunking_strategy_id))
    else:
        await cur.execute("""
            SELECT id FROM text_chunks WHERE document_id = %s
        """, (document_id,))
    chunk_rows = await cur.fetchall()

    if not chunk_rows:
        return []

    chunk_ids = [row[0] for row in chunk_rows]

    # 2. Récupérer les questions associées à ces chunks
    params = chunk_ids
    placeholders = ",".join(["%s"] * len(chunk_ids))
    query = f"""
        SELECT DISTINCT q.question_id, q.content, q.status, q.difficulty_level, q.created_by, q.validated_by, qc.chunk_id, tc.num_page, tc.strategy_id
        FROM text_question_chunks qc
        JOIN text_questions q ON qc.question_id = q.question_id
        JOIN text_chunks tc ON qc.chunk_id = tc.id
        WHERE qc.chunk_id IN ({placeholders})
    """

    if status_filter:
        query += " AND q.status = %s"
        params.append(status_filter)

    if difficulty_filter:
        query += " AND q.difficulty_level = %s"
        params.append(difficulty_filter)

    if theme_filter:
        query += " AND q.theme = %s"
        params.append(theme_filter)

    if nb_limit:
        query += " LIMIT %s"
        params.append(nb_limit)

    await cur.execute(query, params)
    question_rows = await cur.fetchall()

    # 3. Pour chaque question, récupérer les réponses si nécessaire
    for row in question_rows:
        question_id, content, status, difficulty_level, created_by, validated_by, chunk_id, num_page, strategy_id = row
        question = {
            "question_id": question_id,
            "content": content,
            "status": status,
            "difficulty_level": difficulty_level,
            "created_by": created_by,
            "validated_by": validated_by,
            "chunk_id": chunk_id,
            "num_page": num_page,
            "strategy_id": strategy_id,
            "answers": []
        }

        if include_answers:
            # Récupérer les réponses associées
            await cur.execute("""
                SELECT answer_id, content, is_correct, created_by
                FROM text_question_answers
                WHERE question_id = %s
            """, (question_id,))
            answer_rows = await cur.fetchall()

            for answer_row in answer_rows:
                answer_id, answer_content, is_correct, answer_created_by = answer_row
                question["answers"].append({
                    "answer_id": answer_id,
                    "content": answer_content,
                    "is_correct": is_correct,
                    "created_by": answer_created_by
                })

        questions.append(question)

    return questions

async def get_questions_by_chunk_id(
    chunk_id: str,
    conn,
    include_answers: bool = True,
    status_filter: Optional[str] = None
) -> List[Dict]:
    """
    Récupère les questions associées à un chunk de document.

    Args:
        chunk_id (str): L'identifiant du chunk pour lequel récupérer les questions.
        conn (asyncpg.Connection): Connexion à la base de données.
        include_answers (bool): Si True, inclut les réponses associées aux questions.
        status_filter (Optional[str]): Filtre les questions par statut (ex: "generated", "validated").

    Returns:
        List[Dict]: Liste de dictionnaires représentant les questions et leurs réponses.
    """
    questions = []

    async with conn.cursor() as cur:
        # 1. Récupérer les IDs des questions liées au chunk
        query = """
            SELECT q.question_id, q.content, q.status, q.difficulty_level, q.created_by, q.validated_by
            FROM text_questions q
            JOIN text_question_chunks qc ON qc.question_id = q.question_id
            WHERE qc.chunk_id = %s
        """
        params = [chunk_id]

        if status_filter:
            query += " AND q.status = %s"
            params.append(status_filter)

        await cur.execute(query, params)
        question_rows = await cur.fetchall()

        # 2. Pour chaque question, récupérer les réponses si nécessaire
        for row in question_rows:
            question_id, content, status, difficulty_level, created_by, validated_by = row
            question = {
                "question_id": question_id,
                "content": content,
                "status": status,
                "difficulty_level": difficulty_level,
                "created_by": created_by,
                "validated_by": validated_by,
                "answers": []
            }

            if include_answers:
                # Récupérer les réponses associées
                await cur.execute("""
                    SELECT content, is_correct, created_by
                    FROM text_question_answers
                    WHERE question_id = %s
                """, (question_id,))
                answer_rows = await cur.fetchall()

                for answer_row in answer_rows:
                    answer_content, is_correct, answer_created_by = answer_row
                    question["answers"].append({
                        "content": answer_content,
                        "is_correct": is_correct,
                        "created_by": answer_created_by
                    })

            questions.append(question)

    return questions

async def get_all_documents(conn) -> List[Dict]:
    """
    Récupère les informations de base des documents :
    - document_id, file_name (construit depuis storage_id + extension),
    - titre (property_id=1), créateur (property_id=2),
    - created_at, updated_at.

    Args:
        conn: Connexion à la base de données.

    Returns:
        List[Dict]: Liste de tous les documents avec leurs métadonnées.
    """

    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT
                td.id as document_id,
                td.source_id as resource_id,
                CONCAT(m.storage_id, '.', m.extension) as file_name,
                v_title.value as title,
                GROUP_CONCAT(DISTINCT v_creator.value SEPARATOR ', ') as creators,
                td.created_at,
                td.updated_at
            FROM
                text_documents td
            LEFT JOIN
                media m ON td.source_id = m.item_id AND m.extension = "pdf"
            LEFT JOIN
                value v_title ON td.source_id = v_title.resource_id AND v_title.property_id = 1
            LEFT JOIN
                value v_creator ON td.source_id = v_creator.resource_id AND v_creator.property_id = 2
            GROUP BY
                td.id, td.source_id, m.storage_id, m.extension, v_title.value, td.created_at, td.updated_at
            ORDER BY
                td.created_at DESC;
        """)

        results = await cur.fetchall()

        documents = []
        for result in results:
            documents.append({
                "document_id": result[0],
                "resource_id": result[1],
                "file_name": result[2],
                "title": result[3],
                "creator": result[4],
                "created_at": result[5],
                "updated_at": result[6]
            })

        return documents

async def get_document_id_from_resource_id(conn, resource_id: int):
    async with await conn.cursor() as cur:
        await cur.execute("SELECT id FROM text_documents WHERE source_id = %s", (resource_id,))
        result = await cur.fetchone()
        return result

async def get_resource_id_from_document_id(conn, document_id: int):
    async with await conn.cursor() as cur:
        await cur.execute("SELECT source_id FROM text_documents WHERE id = %s", (document_id,))
        result = await cur.fetchone()
        if result:
            return result[0]
        return None



# ============================================================================
# FONCTIONS POUR L'ADMINISTRATION - INDEXATION
# ============================================================================



async def count_documents_with_extracted_text(conn) -> int:
    """
    Compte le nombre de documents qui ont un extrait_text.
    
    Args:
        conn: Connexion MySQL
        
    Returns:
        Nombre de documents avec extracted_text
    """
    try:
        async with conn.cursor() as cur:
            try:
                await cur.execute("SELECT COUNT(*) FROM resource WHERE extracted_text IS NOT NULL AND extracted_text != ''")
                count = (await cur.fetchone())[0] or 0
            except Exception:
                # Si la colonne n'existe pas, retourner 0
                await cur.execute("SELECT COUNT(*) FROM resource")
                count = (await cur.fetchone())[0] or 0
        return count
    except Exception:
        return 0


async def get_documents_with_extracted_text_count() -> int:
    """
    Récupère le nombre de documents avec un champ extracted_text.
    Ouvre et ferme sa propre connexion à la base de données.

    Returns:
        Nombre de documents avec extracted_text
    """
    conn = await get_db_connection()
    try:
        return await count_documents_with_extracted_text(conn)
    finally:
        await conn.close()


async def get_resource_ids_with_extracted_text(conn) -> List[int]:
    """
    Liste les resource_id de la table `resource` qui ont un extracted_text non vide.

    Returns:
        Liste de resource_id (int), triée.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT resource_id FROM resource
            WHERE extracted_text IS NOT NULL AND extracted_text != ''
            ORDER BY resource_id ASC
        """)
        rows = await cur.fetchall()
        return [row[0] for row in rows]


async def get_extracted_text_for_resource(conn, resource_id: int) -> Optional[str]:
    """
    Récupère le champ extracted_text d'un resource.

    Returns:
        Le texte extrait, ou None s'il est absent/vide.
    """
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT extracted_text FROM resource WHERE resource_id = %s LIMIT 1
        """, (resource_id,))
        row = await cur.fetchone()
        if row and row[0]:
            return row[0]
        return None


async def get_pdf_media_items() -> List[Dict[str, Any]]:
    """
    Récupère tous les médias de type PDF depuis la table media.
    
    Returns:
        Liste de dicts avec item_id, storage_id, extension
    """
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT item_id, storage_id, extension 
                FROM media 
                WHERE LOWER(extension) = 'pdf'
            """)
            rows = await cur.fetchall()
            return [
                {"item_id": row[0], "storage_id": row[1], "extension": row[2]}
                for row in rows
            ]
    finally:
        await conn.close()


async def get_pdf_media_item(item_id: int) -> Optional[Dict[str, Any]]:
    """
    Récupère un seul média PDF depuis la table media par son item_id.
    
    Args:
        item_id: L'identifiant de l'item à récupérer
        
    Returns:
        Dict avec item_id, storage_id, extension ou None si non trouvé
    """
    conn = await get_db_connection()
    try:
        async with conn:
            async with conn.cursor() as cur:
                await cur.execute("""
                    SELECT item_id, storage_id, extension 
                    FROM media 
                    WHERE item_id = %s AND LOWER(extension) = 'pdf'
                """, (item_id,))
                row = await cur.fetchone()
                if row:
                    return {"item_id": row[0], "storage_id": row[1], "extension": row[2]}
                return None
    except Exception as e:
        print(e)
        return None






async def get_qdrant_stats() -> Dict[str, int]:
    """
    Récupère les statistiques Qdrant (nombre d'embeddings par collection).
    
    Returns:
        Dictionnaire mapping collection_name -> nombre de points
    """
    embeddings_count = {}
    try:
        collections = qdrant_client.get_collections()
        for collection in collections.collections:
            collection_name = collection.name
            points_count = qdrant_client.get_collection(collection_name).points_count or 0
            embeddings_count[collection_name] = points_count
    except Exception as e:
        print(f"Erreur lors de la récupération des stats Qdrant: {e}")
    
    return embeddings_count


async def get_admin_stats() -> Dict[str, Any]:
    """
    Récupère les statistiques d'indexation pour l'administration.
    
    Note: Non implémentée pour le moment
    """
    raise NotImplementedError("get_admin_stats n'est pas encore implémentée")


# ============================================================================
# FONCTIONS POUR L'INDEXATION DES PDFs DEPUIS M3C
# ============================================================================

# Configuration M3C
M3C_BASE_URL = "https://m3c.universita.corsica/files/original/"


async def get_pdf_name_from_resource_id(conn, resource_id: int) -> str:
    """
    Récupère le nom du PDF avec extension du resource_id fourni.
    """

    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT CONCAT(media.storage_id, ".", extension) AS filename
            FROM media
            WHERE item_id=%s and LOWER(extension) = 'pdf'
        """,(resource_id,))

        filename = (await cur.fetchone())[0]
        return filename

async def get_pdf_url_for_resource(resource_id: int) -> Optional[str]:
    """
    Récupère l'URL du PDF pour un resource_id donné.
    Hypothèse: resource_id correspond à item_id dans la table media.
    
    Args:
        resource_id: L'identifiant du resource (utilisé comme item_id)
        
    Returns:
        URL complète du PDF ou None si non trouvé
    """
    media = await get_pdf_media_item(resource_id)
    if media:
        return f"{M3C_BASE_URL}{media['storage_id']}.{media['extension']}"
    return None


# ============================================================================
# FONCTIONS DE GESTION DES JOBS D'INDEXATION
# ============================================================================

async def create_indexing_job(
    conn,
    job_id: str,
    job_type: str,
    total_items: int,
    parameters: dict = None
) -> bool:
    """Crée un nouveau job d'indexation dans la base de données."""
    try:
        async with conn.cursor() as cur:
            parameters_json = json.dumps(parameters) if parameters else json.dumps({})
            await cur.execute("""
                INSERT INTO indexing_jobs 
                (job_id, job_type, status, total_items, processed_items, progress, parameters)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (
                job_id, job_type, "pending", total_items, 0,
                json.dumps({}), parameters_json
            ))
            return cur.rowcount > 0
    except Exception as e:
        print(f"Erreur création job {job_id}: {e}")
        return False


async def get_indexing_job(conn, job_id: str) -> Optional[dict]:
    """Récupère les informations d'un job d'indexation."""
    try:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT job_id, job_type, status, created_at, updated_at,
                       total_items, processed_items, progress, parameters, error_message
                FROM indexing_jobs
                WHERE job_id = %s
            """, (job_id,))
            row = await cur.fetchone()
            if row:
                return {
                    "job_id": row[0], "job_type": row[1], "status": row[2],
                    "created_at": str(row[3]), "updated_at": str(row[4]),
                    "total_items": row[5], "processed_items": row[6],
                    "progress": json.loads(row[7]) if row[7] else {},
                    "parameters": json.loads(row[8]) if row[8] else {},
                    "error_message": row[9]
                }
            return None
    except Exception as e:
        print(f"Erreur récupération job {job_id}: {e}")
        return None


async def update_indexing_job(
    conn, job_id: str, status: str,
    progress: dict = None, processed_items: int = None,
    error_message: str = None
) -> bool:
    """Met à jour l'état d'un job d'indexation."""
    try:
        async with conn.cursor() as cur:
            updates = ["status = %s"]
            params = [status]
            
            if progress is not None:
                updates.append("progress = %s")
                params.append(json.dumps(progress))
            if processed_items is not None:
                updates.append("processed_items = %s")
                params.append(processed_items)
            if error_message is not None:
                updates.append("error_message = %s")
                params.append(error_message)
            updates.append("updated_at = CURRENT_TIMESTAMP")
            
            query = f"UPDATE indexing_jobs SET {', '.join(updates)} WHERE job_id = %s"
            params.append(job_id)
            await cur.execute(query, tuple(params))
            return cur.rowcount > 0
    except Exception as e:
        print(f"Erreur mise à jour job {job_id}: {e}")
        return False


async def get_latest_job_by_type(conn, job_type: str, exclude_status: list = None) -> Optional[dict]:
    """Récupère le job le plus récent d'un type donné."""
    try:
        async with conn.cursor() as cur:
            query = """
                SELECT job_id, job_type, status, created_at, updated_at,
                       total_items, processed_items, progress, parameters, error_message
                FROM indexing_jobs
                WHERE job_type = %s
            """
            params = [job_type]
            if exclude_status:
                placeholders = ", ".join(["%s"] * len(exclude_status))
                query += f" AND status NOT IN ({placeholders})"
                params.extend(exclude_status)
            query += " ORDER BY created_at DESC LIMIT 1"
            await cur.execute(query, tuple(params))
            row = await cur.fetchone()
            if row:
                return {
                    "job_id": row[0], "job_type": row[1], "status": row[2],
                    "created_at": str(row[3]), "updated_at": str(row[4]),
                    "total_items": row[5], "processed_items": row[6],
                    "progress": json.loads(row[7]) if row[7] else {},
                    "parameters": json.loads(row[8]) if row[8] else {},
                    "error_message": row[9]
                }
            return None
    except Exception as e:
        print(f"Erreur récupération dernier job type {job_type}: {e}")
        return None


async def get_all_indexing_jobs(conn, status_filter: str = None) -> list:
    """Récupère tous les jobs d'indexation."""
    try:
        async with conn.cursor() as cur:
            query = """
                SELECT job_id, job_type, status, created_at, updated_at,
                       total_items, processed_items, progress, parameters, error_message
                FROM indexing_jobs
            """
            params = []
            if status_filter:
                query += " WHERE status = %s"
                params.append(status_filter)
            query += " ORDER BY created_at DESC"
            await cur.execute(query, tuple(params))
            rows = await cur.fetchall()
            return [{
                "job_id": row[0], "job_type": row[1], "status": row[2],
                "created_at": str(row[3]), "updated_at": str(row[4]),
                "total_items": row[5], "processed_items": row[6],
                "progress": json.loads(row[7]) if row[7] else {},
                "parameters": json.loads(row[8]) if row[8] else {},
                "error_message": row[9]
            } for row in rows]
    except Exception as e:
        print(f"Erreur récupération tous les jobs: {e}")
        return []


# Note: La table indexing_jobs doit être créée dans MySQL
# SQL: CREATE TABLE IF NOT EXISTS indexing_jobs (...)

#         # Build the query to fetch chunks with their embeddings
#         query = f"""
#             SELECT

# ============================================================================
# FONCTIONS POUR LES KNOWLEDGE_ITEMS (user_knowledge_model.sql)
# ============================================================================

async def get_valid_documents_with_metadata(conn) -> List[Dict]:
    """
    Récupère les documents validés (VALID_TEXT_RESOURCE_ID) avec leurs document_id
    (text_documents.id), resource_id et titres.

    Réutilise get_resource_basic_metadata pour le titre/auteur.

    Args:
        conn: Connexion à la base de données.

    Returns:
        Liste de dicts {document_id, resource_id, title}.
    """
    documents_info = []
    for resource_id in VALID_TEXT_RESOURCE_ID:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM text_documents "
                "WHERE source_type = 'pdf' AND source_id = %s LIMIT 1",
                (str(resource_id),),
            )
            result = await cur.fetchone()
            document_id = result[0] if result else None

        if document_id:
            metadata = await get_resource_basic_metadata(conn, resource_id)
            title = metadata.get("title") or f"Document {resource_id}"
            documents_info.append({
                "document_id": document_id,
                "resource_id": resource_id,
                "title": title,
            })
    return documents_info


async def get_knowledge_items(
    conn,
    chunk_id: Optional[str] = None,
    limit: int = 100,
) -> List[Dict]:
    """
    Récupère les knowledge_items en base avec leurs entités et thèmes associés.

    Filtrable par chunk_id (knowledge_sources.chunk_id).

    Args:
        conn: Connexion à la base de données.
        chunk_id: Si fourni, ne retourne que les knowledge_items liés à ce chunk.
        limit: Nombre maximum de résultats.

    Returns:
        Liste de dicts {id, proposition, summary, is_verified, verification_notes,
        created_at, updated_at, entities: [...], themes: [...]}.
    """
    async with conn.cursor() as cur:
        if chunk_id is not None:
            await cur.execute(
                """
                SELECT DISTINCT ki.id, ki.proposition, ki.summary, ki.is_verified,
                       ki.verification_notes, ki.created_at, ki.updated_at
                FROM knowledge_items ki
                LEFT JOIN knowledge_sources ks ON ks.knowledge_id = ki.id
                WHERE ks.chunk_id = %s
                ORDER BY ki.created_at DESC
                LIMIT %s
                """,
                (chunk_id, limit),
            )
        else:
            await cur.execute(
                """
                SELECT id, proposition, summary, is_verified, verification_notes,
                       created_at, updated_at
                FROM knowledge_items
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (limit,),
            )
        rows = await cur.fetchall()

        items = []
        for row in rows:
            kid = row[0]
            # Entités liées
            await cur.execute(
                """
                SELECT e.name, e.type, kie.relevance
                FROM knowledge_item_entities kie
                JOIN entities e ON e.id = kie.entity_id
                WHERE kie.knowledge_id = %s
                """,
                (kid,),
            )
            entity_rows = await cur.fetchall()
            entities = [
                {"name": er[0], "type": er[1],
                 "relevance": float(er[2]) if er[2] is not None else 1.0}
                for er in entity_rows
            ]

            # Thèmes liés
            await cur.execute(
                """
                SELECT t.name, kit.relevance
                FROM knowledge_item_themes kit
                JOIN themes t ON t.id = kit.theme_id
                WHERE kit.knowledge_id = %s
                """,
                (kid,),
            )
            theme_rows = await cur.fetchall()
            themes = [
                {"name": tr[0],
                 "relevance": float(tr[1]) if tr[1] is not None else 1.0}
                for tr in theme_rows
            ]

            items.append({
                "id": kid,
                "proposition": row[1],
                "summary": row[2],
                "is_verified": bool(row[3]) if row[3] is not None else False,
                "verification_notes": row[4],
                "created_at": row[5].isoformat() if row[5] else None,
                "updated_at": row[6].isoformat() if row[6] else None,
                "entities": entities,
                "themes": themes,
            })
    return items


async def get_knowledge_items_by_question_id(
    conn,
    question_id: int,
    limit: int = 100,
) -> List[Dict]:
    """
    Récupère les knowledge_items directement liés à une question (lecture seule)
    via la table knowledge_item_questions.

    Args:
        conn: Connexion à la base de données.
        question_id: Identifiant de la question.
        limit: Nombre maximum de résultats.

    Returns:
        Liste de dicts {id, proposition, summary, is_verified, verification_notes,
        created_at, updated_at, relevance, entities: [...], themes: [...]}.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT ki.id, ki.proposition, ki.summary, ki.is_verified,
                   ki.verification_notes, ki.created_at, ki.updated_at,
                   kiq.relevance AS question_relevance
            FROM knowledge_item_questions kiq
            JOIN knowledge_items ki ON ki.id = kiq.knowledge_id
            WHERE kiq.question_id = %s
            ORDER BY kiq.created_at DESC
            LIMIT %s
            """,
            (question_id, limit),
        )
        rows = await cur.fetchall()

        items = []
        for row in rows:
            kid = row[0]
            # Entités liées
            await cur.execute(
                """
                SELECT e.name, e.type, kie.relevance
                FROM knowledge_item_entities kie
                JOIN entities e ON e.id = kie.entity_id
                WHERE kie.knowledge_id = %s
                """,
                (kid,),
            )
            entity_rows = await cur.fetchall()
            entities = [
                {"name": er[0], "type": er[1],
                 "relevance": float(er[2]) if er[2] is not None else 1.0}
                for er in entity_rows
            ]

            # Thèmes liés
            await cur.execute(
                """
                SELECT t.name, kit.relevance
                FROM knowledge_item_themes kit
                JOIN themes t ON t.id = kit.theme_id
                WHERE kit.knowledge_id = %s
                """,
                (kid,),
            )
            theme_rows = await cur.fetchall()
            themes = [
                {"name": tr[0],
                 "relevance": float(tr[1]) if tr[1] is not None else 1.0}
                for tr in theme_rows
            ]

            items.append({
                "id": kid,
                "proposition": row[1],
                "summary": row[2],
                "is_verified": bool(row[3]) if row[3] is not None else False,
                "verification_notes": row[4],
                "created_at": row[5].isoformat() if row[5] else None,
                "updated_at": row[6].isoformat() if row[6] else None,
                "relevance": float(row[7]) if row[7] is not None else 1.0,
                "entities": entities,
                "themes": themes,
            })
    return items


# ============================================================================
# FONCTIONS DE MISE À JOUR DES QUESTIONS ET RÉPONSES
# ============================================================================

async def update_question_and_answers(
    conn,
    question_id: int,
    question_content: Optional[str] = None,
    answers: Optional[List[Dict]] = None,
    deleted_answer_ids: Optional[List[int]] = None
) -> Optional[Dict]:
    """
    Met à jour une question et ses réponses en base de données.
    Met également à jour l'index Qdrant si la question ou une réponse principale a été modifiée.
    
    Args:
        conn: Connexion à la base de données asyncpg
        question_id: ID de la question à mettre à jour
        question_content: Nouveau contenu de la question (optionnel)
        answers: Liste de réponses à mettre à jour ou créer
               Chaque réponse doit avoir : content, is_correct (optionnel), answer_id (optionnel)
        deleted_answer_ids: Liste des IDs des réponses à supprimer
    
    Returns:
        Optional[Dict]: Question mise à jour avec ses réponses, ou None si non trouvée
    """
    async with conn.cursor() as cur:
        # 1. Vérifier que la question existe
        await cur.execute("""
            SELECT question_id FROM text_questions WHERE question_id = %s
        """, (question_id,))
        question_exists = await cur.fetchone()
        
        if not question_exists:
            return None
        
        # 2. Mettre à jour le contenu de la question si fourni
        if question_content is not None:
            await cur.execute("""
                UPDATE text_questions 
                SET content = %s
                WHERE question_id = %s
            """, (question_content, question_id))
        
        # 3. Supprimer les réponses marquées pour suppression
        if deleted_answer_ids:
            for answer_id in deleted_answer_ids:
                await cur.execute("""
                    DELETE FROM text_question_answers 
                    WHERE answer_id = %s
                """, (answer_id,))
        
        # 4. Traiter chaque réponse (mise à jour ou insertion)
        if answers:
            for answer in answers:
                answer_id = answer.get("answer_id")
                content = answer.get("content")
                is_correct = answer.get("is_correct", False)
                
                if answer_id:
                    # Mettre à jour la réponse existante
                    await cur.execute("""
                        UPDATE text_question_answers 
                        SET content = %s, is_correct = %s
                        WHERE answer_id = %s
                    """, (content, is_correct, answer_id))
                else:
                    # Insérer une nouvelle réponse
                    await cur.execute("""
                        INSERT INTO text_question_answers 
                        (question_id, content, is_correct, created_by)
                        VALUES (%s, %s, %s, %s)
                    """, (question_id, content, is_correct, 1))
        
        # 5. Mettre à jour Qdrant si la question ou une réponse principale a été modifiée
        if question_content is not None or (answers and any(a.get("is_correct") for a in answers)):
            # Récupérer la question
            await cur.execute("SELECT content FROM text_questions WHERE question_id = %s", (question_id,))
            question_row = await cur.fetchone()
            if not question_row:
                return None

            # Récupérer la réponse principale (is_correct=True)
            main_answer = None
            if answers:
                for answer in answers:
                    if answer.get("is_correct"):
                        main_answer = answer.get("content")
                        break
            else:
                await cur.execute(
                    "SELECT content FROM text_question_answers WHERE question_id = %s AND is_correct = TRUE LIMIT 1",
                    (question_id,)
                )
                answer_row = await cur.fetchone()
                if answer_row:
                    main_answer = answer_row[0]

            # Mettre à jour Qdrant
            await index_question_in_qdrant(
                question_id=question_id,
                content=question_row[0] if question_content is None else question_content,
                main_answer=main_answer
            )
        
        # 6. Récupérer la question mise à jour avec ses réponses
        updated_question = await get_question_by_id(conn, question_id, include_answers=True)
        
        return updated_question


# ============================================================================
# FONCTIONS DE GESTION DES SESSIONS DE LECTURE DE DOCUMENTS
# ============================================================================

async def start_document_reading_session(
    conn,
    resource_id: int,
    user_id: Optional[int] = None,
    anonymous_id: Optional[str] = None,
    num_page: Optional[int] = None,
    metadata: Optional[dict] = None,
) -> Optional[int]:
    """
    Enregistre l'ouverture d'un document PDF dans la table document_reading_sessions.

    Args:
        user_id: user_id de la table users si l'utilisateur est connecté
        anonymous_id: Identifiant anonyme persistant (localStorage) si non connecté
        resource_id: resource_id (table value) du document ouvert
        num_page: Numéro de page ciblé à l'ouverture, si connu
        metadata: Métadonnées supplémentaires (session RAG, page d'origine, etc.)

    Returns:
        reading_session_id ou None en cas d'erreur
    """
    if user_id is None and not anonymous_id:
        print("Erreur ouverture session de lecture: user_id et anonymous_id absents.")
        return None
    try:
        async with conn.cursor() as cur:
            await cur.execute("""
                INSERT INTO document_reading_sessions
                (user_id, anonymous_id, resource_id, num_page, opened_at, metadata)
                VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP, %s)
            """, (
                user_id, anonymous_id, resource_id, num_page,
                json.dumps(metadata) if metadata else None
            ))
            return cur.lastrowid
    except Exception as e:
        print(f"Erreur ouverture session de lecture pour resource_id={resource_id}: {e}")
        return None


async def close_document_reading_session(
    conn,
    reading_session_id: int,
    close_reason: str,
) -> Optional[dict]:
    """
    Enregistre la fermeture d'une session de lecture: complète closed_at,
    close_reason et duration_seconds (calculée côté serveur).

    Args:
        reading_session_id: Identifiant de la session de lecture à clore
        close_reason: 'button', 'document_change' ou 'page_hide'

    Returns:
        Dictionnaire {closed_at, duration_seconds} ou None en cas d'erreur
    """
    try:
        async with conn.cursor() as cur:
            await cur.execute("""
                UPDATE document_reading_sessions
                SET closed_at = CURRENT_TIMESTAMP,
                    close_reason = %s,
                    duration_seconds = TIMESTAMPDIFF(SECOND, opened_at, CURRENT_TIMESTAMP)
                WHERE reading_session_id = %s
                  AND closed_at IS NULL
            """, (close_reason, reading_session_id))
            if cur.rowcount == 0:
                return None
            await cur.execute("""
                SELECT closed_at, duration_seconds
                FROM document_reading_sessions
                WHERE reading_session_id = %s
            """, (reading_session_id,))
            row = await cur.fetchone()
            if row:
                return {"closed_at": str(row[0]), "duration_seconds": row[1]}
            return None
    except Exception as e:
        print(f"Erreur fermeture session de lecture {reading_session_id}: {e}")
        return None


# ============================================================================
# FONCTIONS POUR LES OBSERVATIONS MANUELLES (admin) - user_knowledge_model.sql
# ============================================================================

async def get_observation_users(conn) -> List[Dict]:
    """
    Liste les utilisateurs concernés par des observations ou un profil :
    comptes de la table users et profils user_profiles (schéma user_knowledge_model.sql).

    Returns:
        Liste de dicts {user_id, label, source} triée par label.
    """
    users: Dict[str, Dict] = {}

    async with conn.cursor() as cur:
        await cur.execute("SELECT user_id, username FROM users ORDER BY username")
        for row in await cur.fetchall():
            users[str(row[0])] = {"user_id": str(row[0]), "label": row[1], "source": "users"}

    try:
        async with conn.cursor() as cur:
            await cur.execute("SELECT user_id FROM user_profiles")
            for row in await cur.fetchall():
                uid = str(row[0])
                if uid not in users:
                    users[uid] = {"user_id": uid, "label": f"Profil {uid}", "source": "user_profiles"}
    except Exception as e:
        print(f"Avertissement: table user_profiles indisponible: {e}")

    return sorted(users.values(), key=lambda u: u["label"].lower())


async def get_observation_target_options(conn, target_type: str, search: Optional[str] = None, limit: int = 200) -> List[Dict]:
    """
    Liste les cibles possibles d'une observation pour un type donné.

    Args:
        conn: Connexion MySQL.
        target_type: 'knowledge', 'theme' ou 'entity'.
        search: Filtre optionnel sur le libellé.
        limit: Nombre maximum de résultats.

    Returns:
        Liste de dicts {id, label, extra}.
    """
    tables = {
        "knowledge": ("knowledge_items", "proposition", "summary"),
        "theme": ("themes", "name", "description"),
        "entity": ("entities", "name", "type"),
    }
    if target_type not in tables:
        return []
    table, label_col, extra_col = tables[target_type]

    query = f"SELECT id, {label_col}, {extra_col} FROM {table}"
    params: list = []
    if search:
        query += f" WHERE {label_col} LIKE %s"
        params.append(f"%{search}%")
    query += f" ORDER BY {label_col} LIMIT %s"
    params.append(limit)

    async with conn.cursor() as cur:
        await cur.execute(query, tuple(params))
        rows = await cur.fetchall()

    return [
        {"id": row[0], "label": (row[1] or "")[:200], "extra": row[2]}
        for row in rows
    ]


async def get_observation_chunk_options(conn, search: Optional[str] = None, limit: int = 100) -> List[Dict]:
    """
    Liste les chunks (text_chunks) pour le contexte d'une observation.

    Returns:
        Liste de dicts {id, document_id, content, num_page, strategy_id}.
    """
    query = "SELECT id, document_id, content, num_page, strategy_id FROM text_chunks"
    params: list = []
    if search:
        query += " WHERE content LIKE %s"
        params.append(f"%{search}%")
    query += " ORDER BY document_id, id LIMIT %s"
    params.append(limit)

    async with conn.cursor() as cur:
        await cur.execute(query, tuple(params))
        rows = await cur.fetchall()

    return [
        {"id": row[0], "document_id": row[1], "content": (row[2] or "")[:200], "num_page": row[3], "strategy_id": row[4]}
        for row in rows
    ]


async def create_manual_observation(
    conn,
    user_id: str,
    observation_type: str,
    specific_type: str,
    context: Dict,
    confidence: float = 1.0,
    is_raw: bool = True,
    payload: Optional[Dict] = None,
    targets: Optional[List[Dict]] = None,
) -> Optional[Dict]:
    """
    Insère une observation manuelle (démo admin) dans le schéma user_knowledge_model.sql :
    une ligne dans observations, éventuellement un payload structuré dans
    observation_payloads et les cibles dans observation_targets.

    Args:
        conn: Connexion MySQL.
        user_id: Identifiant de l'utilisateur observé (observations.user_id, VARCHAR(100)).
        observation_type: 'declarative', 'behavioral' ou 'evaluative'.
        specific_type: Type spécifique libre (ex: 'language', 'click', 'free_response').
        context: Contexte JSON (page, session_id, resource_id, device...).
        confidence: Fiabilité de l'interprétation (0-1).
        is_raw: Vrai si l'observation est une donnée brute.
        payload: Donnée brute ou structurée (payload_type='structured').
        targets: Liste de {target_type, target_id, weight} avec target_type
                  parmi 'knowledge', 'theme', 'entity' ou 'chunk'.

    Returns:
        Dict {observation_id, targets_count, payload_saved} ou None en cas d'erreur.
    """
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO observations
                    (user_id, observation_type, specific_type, timestamp, context, confidence, is_raw)
                VALUES (%s, %s, %s, CURRENT_TIMESTAMP, %s, %s, %s)
                """,
                (
                    user_id[:100],
                    observation_type,
                    specific_type[:100] if specific_type else "manual",
                    json.dumps(context) if context else json.dumps({}),
                    confidence,
                    is_raw,
                ),
            )
            observation_id = cur.lastrowid

            payload_saved = False
            if payload is not None:
                await cur.execute(
                    """
                    INSERT INTO observation_payloads (observation_id, payload_type, payload, metadata)
                    VALUES (%s, 'structured', %s, %s)
                    """,
                    (
                        observation_id,
                        json.dumps(payload),
                        json.dumps({"origin": "manual_admin"}),
                    ),
                )
                payload_saved = True

            targets_count = 0
            for target in targets or []:
                await cur.execute(
                    """
                    INSERT IGNORE INTO observation_targets
                        (observation_id, target_type, target_id, weight)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        observation_id,
                        target["target_type"],
                        target["target_id"],
                        target.get("weight", 1.0),
                    ),
                )
                targets_count += 1

        await conn.commit()
        return {
            "observation_id": observation_id,
            "targets_count": targets_count,
            "payload_saved": payload_saved,
        }
    except Exception as e:
        print(f"Erreur création observation manuelle pour user_id={user_id}: {e}")
        await conn.rollback()
        return None


async def get_manual_observations(
    conn,
    user_id: Optional[str] = None,
    observation_type: Optional[str] = None,
    limit: int = 50,
) -> List[Dict]:
    """
    Récupère les observations les plus récentes, filtrables par utilisateur et type,
    avec leurs cibles et payloads pour l'affichage de démonstration.

    Args:
        conn: Connexion MySQL.
        user_id: Filtre optionnel sur observations.user_id.
        observation_type: Filtre optionnel ('declarative', 'behavioral', 'evaluative').
        limit: Nombre maximum d'observations.

    Returns:
        Liste de dicts {id, user_id, observation_type, specific_type, timestamp,
        confidence, is_raw, context, targets: [{target_type, target_id, weight, label}],
        payloads: [{payload_type, payload}]}.
    """
    where_clauses = []
    params: list = []
    if user_id:
        where_clauses.append("o.user_id = %s")
        params.append(user_id)
    if observation_type:
        where_clauses.append("o.observation_type = %s")
        params.append(observation_type)

    query = """
        SELECT o.id, o.user_id, o.observation_type, o.specific_type, o.timestamp,
               o.confidence, o.is_raw, o.context
        FROM observations o
    """
    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)
    query += " ORDER BY o.timestamp DESC, o.id DESC LIMIT %s"
    params.append(limit)

    async with conn.cursor() as cur:
        await cur.execute(query, tuple(params))
        rows = await cur.fetchall()
        if not rows:
            return []

        observations = []
        for row in rows:
            obs_id = row[0]
            context = {}
            try:
                context = json.loads(row[7]) if row[7] else {}
            except (TypeError, ValueError):
                context = {"raw": str(row[7])}

            await cur.execute(
                """
                SELECT ot.target_type, ot.target_id, ot.weight
                FROM observation_targets ot
                WHERE ot.observation_id = %s
                """,
                (obs_id,),
            )
            target_rows = await cur.fetchall()
            targets = []
            for tr in target_rows:
                label = None
                label_queries = {
                    "knowledge": "SELECT proposition FROM knowledge_items WHERE id = %s",
                    "theme": "SELECT name FROM themes WHERE id = %s",
                    "entity": "SELECT name FROM entities WHERE id = %s",
                }
                if tr[0] in label_queries:
                    await cur.execute(label_queries[tr[0]], (tr[1],))
                    label_row = await cur.fetchone()
                    label = label_row[0] if label_row else None
                targets.append({
                    "target_type": tr[0],
                    "target_id": tr[1],
                    "weight": float(tr[2]) if tr[2] is not None else 1.0,
                    "label": (label or "")[:200],
                })

            await cur.execute(
                """
                SELECT payload_type, payload
                FROM observation_payloads
                WHERE observation_id = %s
                """,
                (obs_id,),
            )
            payload_rows = await cur.fetchall()
            payloads = []
            for pr in payload_rows:
                try:
                    payloads.append({"payload_type": pr[0], "payload": json.loads(pr[1]) if pr[1] else None})
                except (TypeError, ValueError):
                    payloads.append({"payload_type": pr[0], "payload": {"raw": str(pr[1])}})

            observations.append({
                "id": obs_id,
                "user_id": row[1],
                "observation_type": row[2],
                "specific_type": row[3],
                "timestamp": str(row[4]) if row[4] else None,
                "confidence": float(row[5]) if row[5] is not None else 1.0,
                "is_raw": bool(row[6]) if row[6] is not None else True,
                "context": context,
                "targets": targets,
                "payloads": payloads,
            })

    return observations


# ============================================================================
# OBSERVATION DE LECTURE DE DOCUMENTS (m3c-chatbot) - schéma observations
# ============================================================================

async def record_document_reading_open_observation(
    conn,
    user_id: Optional[int],
    anonymous_id: Optional[str],
    resource_id: int,
    num_page: Optional[int] = None,
    reading_session_id: Optional[int] = None,
    metadata: Optional[dict] = None,
) -> Optional[int]:
    """
    Crée l'observation comportementale de lecture à l'ouverture d'un PDF
    dans m3c-chatbot (table observations du schéma user_knowledge_model.sql).

    L'utilisateur observé est identifié par son user_id (int, table users) s'il
    est connecté, sinon par son identifiant anonyme persistant.

    Args:
        conn: Connexion MySQL.
        user_id: user_id (int) de l'utilisateur connecté, sinon None.
        anonymous_id: Identifiant anonyme persistant (localStorage) si non connecté.
        resource_id: resource_id du document ouvert.
        num_page: Numéro de page ciblé à l'ouverture.
        reading_session_id: Identifiant de la session de lecture (document_reading_sessions).
        metadata: Métadonnées du client (page d'origine, etc.).

    Returns:
        L'ID de l'observation créée, ou None en cas d'erreur.
    """
    obs_user_id = str(user_id) if user_id is not None else (anonymous_id or "anonymous")
    context = {"page": "m3c-chatbot.html", "resource_id": resource_id}
    if reading_session_id is not None:
        context["reading_session_id"] = reading_session_id
    if num_page is not None:
        context["num_page"] = num_page
    if metadata:
        context.update(metadata)

    payload = {
        "event": "document_reading_open",
        "resource_id": resource_id,
        "num_page": num_page,
        "reading_session_id": reading_session_id,
    }

    result = await create_manual_observation(
        conn,
        user_id=obs_user_id,
        observation_type="behavioral",
        specific_type="document_reading",
        context=context,
        confidence=1.0,
        is_raw=True,
        payload=payload,
        targets=None,
    )
    return result["observation_id"] if result else None


async def complete_document_reading_observation(
    conn,
    reading_session_id: int,
    duration_seconds: Optional[int],
    close_reason: str,
) -> bool:
    """
    Complète l'observation de lecture d'ouverture avec un payload 'processed'
    contenant la durée de lecture et la raison de fermeture
    (table observation_payloads, PK (observation_id, payload_type)).

    L'observation d'ouverture est retrouvée via context->'$.reading_session_id'.

    Args:
        conn: Connexion MySQL.
        reading_session_id: Identifiant de la session de lecture fermée.
        duration_seconds: Durée de lecture en secondes (calculée côté serveur).
        close_reason: 'button', 'document_change' ou 'page_hide'.

    Returns:
        True si le payload a été ajouté, False sinon.
    """
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id FROM observations
                WHERE JSON_EXTRACT(context, '$.reading_session_id') = %s
                ORDER BY id DESC
                LIMIT 1
                """,
                (reading_session_id,),
            )
            row = await cur.fetchone()
            if not row:
                return False
            observation_id = row[0]
            await cur.execute(
                """
                INSERT INTO observation_payloads (observation_id, payload_type, payload, metadata)
                VALUES (%s, 'processed', %s, %s)
                """,
                (
                    observation_id,
                    json.dumps({
                        "event": "document_reading_close",
                        "reading_session_id": reading_session_id,
                        "close_reason": close_reason,
                        "duration_seconds": duration_seconds,
                    }),
                    json.dumps({"origin": "document_reading_session"}),
                ),
            )
        await conn.commit()
        return True
    except Exception as e:
        print(f"Erreur compl\u00e8tement observation lecture session {reading_session_id}: {e}")
        await conn.rollback()
        return False


async def record_answer_evaluation_observation(
    conn,
    user_id: Optional[int],
    anonymous_id: Optional[str],
    session_id: str,
    document_id: int,
    question_id: int,
    question_text: str,
    user_answer: str,
    message_type: str,
    score: Optional[int] = None,
    feedback: Optional[str] = None,
    evaluator_models: Optional[list] = None,
    individual_evaluations: Optional[list] = None,
    metadata: Optional[dict] = None,
) -> Optional[int]:
    """
    Crée l'observation évaluative correspondant à la réponse d'un utilisateur
    à une question posée par le système (table observations du schéma
    user_knowledge_model.sql).

    L'utilisateur observé est identifié par son user_id (int, table users) s'il
    est connecté, sinon par son identifiant anonyme persistant.

    Args:
        conn: Connexion MySQL.
        user_id: user_id (int) de l'utilisateur connecté, sinon None.
        anonymous_id: Identifiant anonyme persistant (localStorage) si non connecté.
        session_id: Identifiant de la session de questions/réponses.
        document_id: Identifiant du document sur lequel porte la session.
        question_id: Identifiant de la question posée.
        question_text: Texte de la question posée.
        user_answer: Réponse envoyée par l'utilisateur.
        message_type: Type de message calculé (reponse, demande_renseignement,
                      hors_sujet, autre).
        score: Note finale attribuée à la réponse (si évaluée).
        feedback: Commentaire final retourné à l'utilisateur (si évalué).
        evaluator_models: Liste des modèles évaluateurs utilisés.
        individual_evaluations: Évaluations individuelles des évaluateurs.
        metadata: Métadonnées supplémentaires (page d'origine, etc.).

    Returns:
        L'ID de l'observation créée, ou None en cas d'erreur.
    """
    obs_user_id = str(user_id) if user_id is not None else (anonymous_id or "anonymous")
    context = {
        "page": "m3c-chatbot.html",
        "session_id": session_id,
        "document_id": document_id,
        "question_id": question_id,
    }
    if metadata:
        context.update(metadata)
    payload = {
        "event": "answer_evaluation",
        "session_id": session_id,
        "document_id": document_id,
        "question_id": question_id,
        "question_text": question_text,
        "user_answer": user_answer,
        "message_type": message_type,
        "score": score,
        "feedback": feedback,
        "evaluator_models": evaluator_models,
        "individual_evaluations": individual_evaluations,
    }
    result = await create_manual_observation(
        conn,
        user_id=obs_user_id,
        observation_type="evaluative",
        specific_type="answer_evaluation",
        context=context,
        confidence=1.0,
        is_raw=True,
        payload=payload,
        targets=None,
    )
    return result["observation_id"] if result else None

async def record_knowledge_items_evaluation_observations(
    conn,
    user_id: Optional[int],
    anonymous_id: Optional[str],
    session_id: str,
    document_id: int,
    question_id: int,
    question_text: str,
    user_answer: str,
    message_type: str,
    score: Optional[int] = None,
    feedback: Optional[str] = None,
    evaluator_models: Optional[list] = None,
    individual_evaluations: Optional[list] = None,
    metadata: Optional[dict] = None,
) -> List[int]:
    """
    Pour chaque élément de connaissance lié à la question (table
    knowledge_item_questions), crée une observation évaluative ciblée
    (observation_targets de type 'knowledge') portant le score de maîtrise
    dérivé de la note attribuée à la réponse, puis met à jour l'état de
    connaissance de l'utilisateur pour cet élément (user_knowledge_states).

    Args:
        conn: Connexion MySQL.
        user_id: user_id (int) de l'utilisateur connecté, sinon None.
        anonymous_id: Identifiant anonyme persistant (localStorage) si non connecté.
        session_id: Identifiant de la session de questions/réponses.
        document_id: Identifiant du document sur lequel porte la session.
        question_id: Identifiant de la question posée.
        question_text: Texte de la question posée.
        user_answer: Réponse envoyée par l'utilisateur.
        message_type: Type de message calculé (reponse, demande_renseignement,
                      hors_sujet, autre).
        score: Note finale attribuée à la réponse (si évaluée).
        feedback: Commentaire final retourné à l'utilisateur (si évalué).
        evaluator_models: Liste des modèles évaluateurs utilisés.
        individual_evaluations: Évaluations individuelles des évaluateurs.
        metadata: Métadonnées supplémentaires (page d'origine, etc.).

    Returns:
        Liste des IDs des observations créées (une par élément de connaissance),
        vide en cas d'erreur ou si aucun élément n'est lié à la question.
    """
    obs_user_id = str(user_id) if user_id is not None else (anonymous_id or "anonymous")

    knowledge_items = await get_knowledge_items_by_question_id(conn, question_id)
    if not knowledge_items:
        return []

    if metadata:
        context = dict(metadata)
    else:
        context = {}
    context.update({
        "page": "m3c-chatbot.html",
        "session_id": session_id,
        "document_id": document_id,
        "question_id": question_id,
    })

    created_observation_ids: List[int] = []
    try:
        async with conn.cursor() as cur:
            for item in knowledge_items:
                knowledge_id = item["id"]
                relevance = float(item.get("relevance", 1.0) or 1.0)
                # score de maîtrise (0-1) dérivé de la note sur 10
                mastery_score = (max(0.0, min(10.0, float(score))) / 10.0) if score is not None else 0.0
                # état de connaissance dérivé du score de maîtrise (règle documentée, cf. knowledge.interpretability)
                status = compute_status(mastery_score)
                # incertitude du juge LLM (dispersion des évaluations individuelles)
                uncertainty = compute_uncertainty(individual_evaluations)

                await cur.execute(
                    """
                    INSERT INTO observations
                        (user_id, observation_type, specific_type, timestamp, context, confidence, is_raw)
                    VALUES (%s, 'evaluative', 'knowledge_item_evaluation', CURRENT_TIMESTAMP, %s, %s, TRUE)
                    """,
                    (
                        obs_user_id[:100],
                        json.dumps(context),
                        relevance,
                    ),
                )
                observation_id = cur.lastrowid
                created_observation_ids.append(observation_id)

                payload = {
                    "event": "knowledge_item_evaluation",
                    "session_id": session_id,
                    "document_id": document_id,
                    "question_id": question_id,
                    "question_text": question_text,
                    "user_answer": user_answer,
                    "message_type": message_type,
                    "knowledge_id": knowledge_id,
                    "knowledge_proposition": item.get("proposition"),
                    "question_relevance": relevance,
                    "mastery_score": mastery_score,
                    "knowledge_status": status,
                    "score": score,
                    "feedback": feedback,
                    "evaluator_models": evaluator_models,
                    "individual_evaluations": individual_evaluations,
                }
                await cur.execute(
                    """
                    INSERT INTO observation_payloads (observation_id, payload_type, payload, metadata)
                    VALUES (%s, 'structured', %s, %s)
                    """,
                    (
                        observation_id,
                        json.dumps(payload),
                        json.dumps({"origin": "question_session"}),
                    ),
                )

                # Lien observation -> élément de connaissance
                await cur.execute(
                    """
                    INSERT IGNORE INTO observation_targets (observation_id, target_type, target_id, weight)
                    VALUES (%s, 'knowledge', %s, %s)
                    """,
                    (observation_id, str(knowledge_id), relevance),
                )

                # Dernière déclaration du visiteur pour cet élément : en cas de
                # contradiction avec l'évaluation, on ne tranche pas arbitrairement,
                # on marque l'état (has_conflict) -> état affiché dérivé « à clarifier ».
                await cur.execute(
                    """
                    SELECT op.payload FROM observations o
                    JOIN observation_targets ot ON ot.observation_id = o.id
                        AND ot.target_type = 'knowledge' AND ot.target_id = %s
                    JOIN observation_payloads op ON op.observation_id = o.id
                        AND op.payload_type = 'structured'
                    WHERE o.user_id = %s AND o.observation_type = 'declarative'
                    ORDER BY o.timestamp DESC, o.id DESC
                    LIMIT 1
                    """,
                    (str(knowledge_id), obs_user_id),
                )
                decl_row = await cur.fetchone()
                declared_status = None
                if decl_row and decl_row[0]:
                    try:
                        declared_status = json.loads(decl_row[0]).get("declared_status")
                    except (TypeError, ValueError):
                        declared_status = None

                # État avant mise à jour (pour l'historique du modèle)
                await cur.execute(
                    """
                    SELECT status, score, confidence, has_conflict FROM user_knowledge_states
                    WHERE user_id = %s AND knowledge_id = %s
                    """,
                    (obs_user_id, knowledge_id),
                )
                old_state = await cur.fetchone()
                old_has_conflict = bool(old_state[3]) if old_state else False
                has_conflict = (
                    detect_conflict(declared_status, mastery_score)
                    if declared_status
                    else old_has_conflict
                )

                # Mise à jour de l'état de connaissance de l'utilisateur
                # (user_knowledge_states). En cas de mise à jour, on conserve
                # le meilleur score atteint et le meilleur état associé.
                await cur.execute(
                    """
                    INSERT INTO user_knowledge_states
                        (user_id, knowledge_id, status, score, confidence, uncertainty, has_conflict, last_interaction_at)
                    VALUES (%s, %s, %s, %s, 1.0, %s, %s, CURRENT_TIMESTAMP)
                    ON DUPLICATE KEY UPDATE
                        score = GREATEST(score, VALUES(score)),
                        status = IF(VALUES(score) > score,
                                    VALUES(status),
                                    IF(status = 'demonstrated' OR (status = 'developing' AND VALUES(status) = 'encountered'),
                                         status,
                                         VALUES(status))),
                        confidence = 1.0,
                        uncertainty = COALESCE(VALUES(uncertainty), uncertainty),
                        has_conflict = VALUES(has_conflict),
                        last_interaction_at = CURRENT_TIMESTAMP
                    """,
                    (obs_user_id, knowledge_id, status, mastery_score, uncertainty, has_conflict),
                )

                # Preuve traçable : observation -> état du modèle (auditabilité)
                await cur.execute(
                    """
                    INSERT INTO model_evidences
                        (user_id, evidence_type, reference_id, observation_id, weight, contribution_note)
                    VALUES (%s, 'knowledge_state', %s, %s, %s, %s)
                    """,
                    (
                        obs_user_id,
                        knowledge_id,
                        observation_id,
                        relevance,
                        f"evaluative: note {score}/10 -> score {round(mastery_score, 2)}, statut {status}",
                    ),
                )

                # Historique du modèle
                await cur.execute(
                    """
                    INSERT INTO user_model_history
                        (user_id, change_type, affected_table, affected_id, old_value, new_value, trigger_observation_id, changed_by)
                    VALUES (%s, 'knowledge_state_changed', 'user_knowledge_states', %s, %s, %s, %s, 'evaluation')
                    """,
                    (
                        obs_user_id,
                        knowledge_id,
                        json.dumps(
                            {
                                "status": old_state[0],
                                "score": float(old_state[1]) if old_state[1] is not None else None,
                                "confidence": float(old_state[2]) if old_state[2] is not None else None,
                            }
                        )
                        if old_state
                        else None,
                        json.dumps(
                            {
                                "status": status,
                                "score": round(mastery_score, 2),
                                "uncertainty": uncertainty,
                                "has_conflict": has_conflict,
                            }
                        ),
                        observation_id,
                    ),
                )
        await conn.commit()
    except Exception as e:
        print(f"Erreur lors de l'enregistrement des évaluations des éléments de connaissance "
              f"pour question_id={question_id}: {e}")
        await conn.rollback()
        return []
    return created_observation_ids


async def get_knowledge_items_by_theme(
    conn,
    theme_id: int,
    limit: int = 50,
) -> List[Dict]:
    """
    Liste les lments de connaissance associs  un thme (knowledge_item_themes).

    Args:
        conn: Connexion MySQL.
        theme_id: Identifiant du thme (themes.id).
        limit: Nombre maximum d'lments retourns.

    Returns:
        Liste de dicts {id, proposition, summary, relevance}.
    """
    query = """
        SELECT ki.id, ki.proposition, ki.summary, kit.relevance
        FROM knowledge_items ki
        JOIN knowledge_item_themes kit ON kit.knowledge_id = ki.id
        WHERE kit.theme_id = %s
        ORDER BY kit.relevance DESC, ki.id
        LIMIT %s
    """
    async with conn.cursor(aiomysql.DictCursor) as cur:
        await cur.execute(query, (theme_id, limit))
        rows = await cur.fetchall()
    for row in rows:
        if row.get("relevance") is not None:
            row["relevance"] = float(row["relevance"])
    return rows


async def get_user_knowledge_states_for_items(
    conn,
    user_id: str,
    knowledge_ids: List[int],
) -> Dict[int, Dict]:
    """
    Rcupre les tats de connaissance d'un utilisateur pour un ensemble
    d'lments de connaissance (user_knowledge_states).

    Args:
        conn: Connexion MySQL.
        user_id: Identifiant de l'utilisateur (VARCHAR(100)).
        knowledge_ids: Liste d'identifiants d'lments de connaissance.

    Returns:
        Dict {knowledge_id: {status, score, confidence, updated_at}}.
    """
    if not knowledge_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(knowledge_ids))
    query = f"""
        SELECT knowledge_id, status, score, confidence, updated_at
        FROM user_knowledge_states
        WHERE user_id = %s AND knowledge_id IN ({placeholders})
    """
    async with conn.cursor(aiomysql.DictCursor) as cur:
        await cur.execute(query, (user_id, *knowledge_ids))
        rows = await cur.fetchall()
    result: Dict[int, Dict] = {}
    for row in rows:
        result[row["knowledge_id"]] = {
            "status": row["status"],
            "score": float(row["score"]) if row.get("score") is not None else None,
            "confidence": float(row["confidence"]) if row.get("confidence") is not None else None,
            "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
        }
    return result


async def record_profile_visibility_consent(
    conn,
    user_id: str,
    visible: bool,
    metadata: Optional[dict] = None,
) -> Optional[int]:
    """
    Enregistre le consentement du visiteur à la visibilité de son profil
    (ouverture du profil = traitement de données à finalité explicite).

    Crée une observation déclarative (specific_type='profile_visibility_consent',
    traçable comme toute observation) et met à jour user_profiles.profile_visible.

    Args:
        conn: Connexion MySQL.
        user_id: Identifiant de l'utilisateur.
        visible: True si le visiteur consent à la visibilité de son profil.
        metadata: Métadonnées supplémentaires (page d'origine, etc.).

    Returns:
        ID de l'observation créée, ou None en cas d'erreur.
    """
    context: Dict[str, Any] = dict(metadata or {})
    context.update({
        "page": "profile",
        "profile_visible": bool(visible),
    })
    payload = {
        "event": "profile_visibility_consent",
        "profile_visible": bool(visible),
        "origin": "visitor_consent",
    }
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO observations
                    (user_id, observation_type, specific_type, timestamp, context, confidence, is_raw)
                VALUES (%s, 'declarative', 'profile_visibility_consent', CURRENT_TIMESTAMP, %s, 1.0, TRUE)
                """,
                (str(user_id)[:100], json.dumps(context)),
            )
            observation_id = cur.lastrowid
            await cur.execute(
                """
                INSERT INTO observation_payloads (observation_id, payload_type, payload, metadata)
                VALUES (%s, 'structured', %s, %s)
                """,
                (observation_id, json.dumps(payload), json.dumps({"origin": "visitor_consent"})),
            )
            await cur.execute(
                "UPDATE user_profiles SET profile_visible = %s WHERE user_id = %s",
                (bool(visible), str(user_id)),
            )
            await cur.execute(
                """
                INSERT INTO user_model_history
                    (user_id, change_type, affected_table, affected_id, old_value, new_value, trigger_observation_id, changed_by)
                VALUES (%s, 'profile_update', 'user_profiles', NULL, %s, %s, %s, 'visitor_consent')
                """,
                (
                    str(user_id),
                    json.dumps({"profile_visible": None}),
                    json.dumps({"profile_visible": bool(visible)}),
                    observation_id,
                ),
            )
        await conn.commit()
        return observation_id
    except Exception as e:
        print(f"Erreur enregistrement consentement visibilité profil pour user_id={user_id}: {e}")
        await conn.rollback()
        return None


async def record_knowledge_declaration(
    conn,
    user_id: str,
    theme_id: int,
    theme_name: str,
    knowledge_id: int,
    knowledge_proposition: str,
    declared_status: str,
    anonymous_id: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> Optional[int]:
    """
    Enregistre une dclaration de connaissance d'un visiteur pour un lment
    de connaissance d'un thme donn.

    Conforme au modle utilisateur/connaissances/observations : une observation
    dclarative (specific_type='knowledge_declaration') cible  la fois le
    thme et l'lment de connaissance, porte le statut dclar dans son
    payload, puis met  jour user_knowledge_states avec le niveau de
    familiarit dclar (confidence 0.6 : dclaration explicite du visiteur).

    Args:
        conn: Connexion MySQL.
        user_id: Identifiant de l'utilisateur (str(user_id) ou identifiant anonyme).
        theme_id: Identifiant du thme dclar.
        theme_name: Nom du thme (pour le contexte de l'observation).
        knowledge_id: Identifiant de l'lment de connaissance dclar.
        knowledge_proposition: Proposition de l'lment de connaissance.
        declared_status: Statut dclar : 'unknown', 'encountered', 'developing', 'demonstrated'.
        anonymous_id: Identifiant anonyme persistant si visiteur non connect.
        metadata: Mtadonnes supplmentaires (page d'origine, etc.).

    Returns:
        ID de l'observation cre, ou None en cas d'erreur.
    """
    declared_score = declared_status_to_score(declared_status)

    context: Dict[str, Any] = dict(metadata or {})
    context.update({
        "page": "knowledge_declaration.html",
        "theme_id": theme_id,
        "theme_name": theme_name,
        "knowledge_id": knowledge_id,
        "declared_status": declared_status,
    })
    if anonymous_id:
        context["anonymous_id"] = anonymous_id

    payload = {
        "event": "knowledge_declaration",
        "theme_id": theme_id,
        "theme_name": theme_name,
        "knowledge_id": knowledge_id,
        "knowledge_proposition": knowledge_proposition,
        "declared_status": declared_status,
        "declared_score": declared_score,
        "origin": "visitor_declaration",
    }

    try:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO observations
                    (user_id, observation_type, specific_type, timestamp, context, confidence, is_raw)
                VALUES (%s, 'declarative', 'knowledge_declaration', CURRENT_TIMESTAMP, %s, 0.6, TRUE)
                """,
                (user_id[:100], json.dumps(context)),
            )
            observation_id = cur.lastrowid

            await cur.execute(
                """
                INSERT INTO observation_payloads (observation_id, payload_type, payload, metadata)
                VALUES (%s, 'structured', %s, %s)
                """,
                (
                    observation_id,
                    json.dumps(payload),
                    json.dumps({"origin": "visitor_declaration"}),
                ),
            )

            await cur.execute(
                """
                INSERT IGNORE INTO observation_targets (observation_id, target_type, target_id, weight)
                VALUES (%s, 'theme', %s, 1.0), (%s, 'knowledge', %s, 1.0)
                """,
                (observation_id, str(theme_id), observation_id, str(knowledge_id)),
            )

            # Dernière observation évaluative pour cet élément : en cas de
            # contradiction avec la déclaration, on ne tranche pas arbitrairement,
            # on marque l'état (has_conflict) -> état affiché dérivé « à clarifier ».
            await cur.execute(
                """
                SELECT op.payload FROM observations o
                JOIN observation_targets ot ON ot.observation_id = o.id
                    AND ot.target_type = 'knowledge' AND ot.target_id = %s
                JOIN observation_payloads op ON op.observation_id = o.id
                    AND op.payload_type = 'structured'
                WHERE o.user_id = %s AND o.observation_type = 'evaluative'
                ORDER BY o.timestamp DESC, o.id DESC
                LIMIT 1
                """,
                (str(knowledge_id), user_id),
            )
            eval_row = await cur.fetchone()
            evaluative_score = None
            if eval_row and eval_row[0]:
                try:
                    evaluative_score = json.loads(eval_row[0]).get("mastery_score")
                except (TypeError, ValueError):
                    evaluative_score = None

            # État avant mise à jour (pour l'historique du modèle)
            await cur.execute(
                """
                SELECT status, score, confidence, has_conflict FROM user_knowledge_states
                WHERE user_id = %s AND knowledge_id = %s
                """,
                (user_id, knowledge_id),
            )
            old_state = await cur.fetchone()
            old_has_conflict = bool(old_state[3]) if old_state else False
            has_conflict = (
                detect_conflict(declared_status, evaluative_score)
                if evaluative_score is not None
                else old_has_conflict
            )

            await cur.execute(
                """
                INSERT INTO user_knowledge_states
                    (user_id, knowledge_id, status, score, confidence, has_conflict, last_interaction_at)
                VALUES (%s, %s, %s, %s, 0.6, %s, CURRENT_TIMESTAMP)
                ON DUPLICATE KEY UPDATE
                    score = VALUES(score),
                    status = VALUES(status),
                    confidence = 0.6,
                    has_conflict = VALUES(has_conflict),
                    last_interaction_at = CURRENT_TIMESTAMP
                """,
                (user_id, knowledge_id, declared_status, declared_score, has_conflict),
            )

            # Preuve traçable : observation -> état du modèle (auditabilité)
            await cur.execute(
                """
                INSERT INTO model_evidences
                    (user_id, evidence_type, reference_id, observation_id, weight, contribution_note)
                VALUES (%s, 'knowledge_state', %s, %s, 1.0, %s)
                """,
                (user_id, knowledge_id, observation_id, f"declarative: statut déclaré {declared_status}"),
            )

            # Historique du modèle
            await cur.execute(
                """
                INSERT INTO user_model_history
                    (user_id, change_type, affected_table, affected_id, old_value, new_value, trigger_observation_id, changed_by)
                VALUES (%s, 'knowledge_state_changed', 'user_knowledge_states', %s, %s, %s, %s, 'visitor_declaration')
                """,
                (
                    user_id,
                    knowledge_id,
                    json.dumps(
                        {
                            "status": old_state[0],
                            "score": float(old_state[1]) if old_state[1] is not None else None,
                            "confidence": float(old_state[2]) if old_state[2] is not None else None,
                        }
                    )
                    if old_state
                    else None,
                    json.dumps(
                        {"status": declared_status, "score": declared_score, "has_conflict": has_conflict}
                    ),
                    observation_id,
                ),
            )
        await conn.commit()
        return observation_id
    except Exception as e:
        print(f"Erreur enregistrement dclaration de connaissance pour user_id={user_id}: {e}")
        await conn.rollback()
        return None


async def record_document_prior_read_declaration(
    conn,
    user_id: str,
    resource_id: int,
    already_read: bool,
    anonymous_id: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> Optional[int]:
    """
    Enregistre la declaration d'un visiteur indiquant s'il a deja consulte
    ou lu un document avant sa visite. Observation declarative
    (specific_type='document_prior_read') sans cible knowledge/theme/entity :
    le document est identifie par resource_id dans le contexte et le payload.

    Args:
        conn: Connexion MySQL.
        user_id: Identifiant de l'utilisateur (str(user_id) ou identifiant anonyme).
        resource_id: Identifiant du document (table value, resource_id).
        already_read: True si le visiteur declare avoir deja lu/consulte le document.
        anonymous_id: Identifiant anonyme persistant si visiteur non connecte.
        metadata: Metadonnees supplementaires (page d'origine, etc.).

    Returns:
        ID de l'observation creee, ou None en cas d'erreur.
    """
    context: Dict[str, Any] = dict(metadata or {})
    context.update({
        "resource_id": resource_id,
        "already_read": already_read,
    })
    if anonymous_id:
        context["anonymous_id"] = anonymous_id

    payload = {
        "event": "document_prior_read_declaration",
        "resource_id": resource_id,
        "already_read": already_read,
        "origin": "visitor_declaration",
    }

    try:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO observations
                    (user_id, observation_type, specific_type, timestamp, context, confidence, is_raw)
                VALUES (%s, 'declarative', 'document_prior_read', CURRENT_TIMESTAMP, %s, 0.6, TRUE)
                """,
                (user_id[:100], json.dumps(context)),
            )
            observation_id = cur.lastrowid

            await cur.execute(
                """
                INSERT INTO observation_payloads (observation_id, payload_type, payload, metadata)
                VALUES (%s, 'structured', %s, %s)
                """,
                (
                    observation_id,
                    json.dumps(payload),
                    json.dumps({"origin": "visitor_declaration"}),
                ),
            )
        await conn.commit()
        return observation_id
    except Exception as e:
        print(f"Erreur enregistrement declaration de lecture prealable pour user_id={user_id}: {e}")
        await conn.rollback()
        return None


# ============================================================================
# CONSTANTES POUR L'INDEXATION DES QUESTIONS DANS QDRANT
# ============================================================================

QUESTIONS_COLLECTION_PREFIX = "questions"
MISTRAL_EMBED_MODEL = "mistral-embed"  # Modèle Mistral pour les embeddings
MISTRAL_EMBED_DIMENSION = 1024          # Dimension des embeddings mistral-embed


# ============================================================================
# FONCTIONS POUR L'INDEXATION DES QUESTIONS DANS QDRANT
# ============================================================================

async def ensure_questions_qdrant_collection(embedder_name: str = MISTRAL_EMBED_MODEL, dimension: int = MISTRAL_EMBED_DIMENSION) -> str:
    """
    Crée la collection Qdrant pour les questions si elle n'existe pas.
    Retourne le nom de la collection.
    """
    collection_name = f"{QUESTIONS_COLLECTION_PREFIX}-{embedder_name}-{dimension}"
    try:
        qdrant_client.get_collection(collection_name)
    except:
        qdrant_client.create_collection(
            collection_name=collection_name,
            vectors_config=models.VectorParams(
                size=dimension,
                distance=models.Distance.COSINE
            )
        )
    return collection_name


def _question_point_id(question_id: int) -> str:
    """
    ID de point Qdrant déterministe pour une question.

    Qdrant n'accepte que des entiers non signés ou des UUID comme ID de point,
    donc on dérive un UUID5 stable du question_id.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"question-{question_id}"))


async def is_question_indexed_in_qdrant(question_id: int, collection_name: str = None) -> bool:
    """
    Vérifie si une question est déjà indexée dans Qdrant.
    """
    if collection_name is None:
        collection_name = f"{QUESTIONS_COLLECTION_PREFIX}-{MISTRAL_EMBED_MODEL}-{MISTRAL_EMBED_DIMENSION}"

    try:
        result = qdrant_client.retrieve(
            collection_name=collection_name,
            ids=[_question_point_id(question_id)],
            with_payload=False,
            with_vectors=False
        )
        return len(result) > 0
    except Exception as e:
        print(f"Erreur lors de la vérification de l'indexation de la question {question_id}: {e}")
        return False


async def generate_question_embedding(
    question_content: str,
    main_answer: str = None,
    api_key: Optional[str] = None
) -> List[float]:
    """
    Génère un embedding pour une question + sa réponse principale via l'API Mistral.
    """
    from embedders.api.MistralEmbedder import MistralEmbedder

    text_to_embed = question_content
    if main_answer:
        text_to_embed = f"Question: {question_content}\nRéponse: {main_answer}"

    embedder = MistralEmbedder(
        api_key=api_key or os.getenv("MISTRAL_API_KEY"),
        model=MISTRAL_EMBED_MODEL,
        dimension=MISTRAL_EMBED_DIMENSION
    )

    try:
        embedding = embedder.embed(text_to_embed)
        return embedding
    except Exception as e:
        print(f"Erreur lors de la génération de l'embedding: {e}")
        raise


async def index_question_in_qdrant(
    question_id: int,
    content: str,
    main_answer: str = None,
    document_id: int = None,
    metadata: dict = None,
    collection_name: str = None,
    api_key: Optional[str] = None
) -> bool:
    """
    Indexe une question dans Qdrant avec son embedding.
    Si la question existe déjà, elle est mise à jour (upsert).
    """
    if collection_name is None:
        collection_name = f"{QUESTIONS_COLLECTION_PREFIX}-{MISTRAL_EMBED_MODEL}-{MISTRAL_EMBED_DIMENSION}"

    await ensure_questions_qdrant_collection(MISTRAL_EMBED_MODEL, MISTRAL_EMBED_DIMENSION)
    print(f"Collection {collection_name} vérifiée.")

    try:
        embedding = await generate_question_embedding(content, main_answer, api_key)

        payload = {
            "question_id": question_id,
            "content": content,
            "type": "question"
        }
        if main_answer:
            payload["main_answer"] = main_answer
        if document_id:
            payload["document_id"] = document_id
        if metadata:
            payload["metadata"] = metadata

        qdrant_client.upsert(
            collection_name=collection_name,
            points=[
                models.PointStruct(
                    id=_question_point_id(question_id),
                    vector=embedding,
                    payload=payload
                )
            ]
        )
        return True
    except Exception as e:
        print(f"Erreur lors de l'indexation de la question {question_id} dans Qdrant: {e}")
        return False


async def delete_question_from_qdrant(question_id: int, collection_name: str = None) -> bool:
    """
    Supprime une question de Qdrant.
    """
    if collection_name is None:
        collection_name = f"{QUESTIONS_COLLECTION_PREFIX}-{MISTRAL_EMBED_MODEL}-{MISTRAL_EMBED_DIMENSION}"

    try:
        qdrant_client.delete(
            collection_name=collection_name,
            points_selector=models.PointIdsList(
                points=[_question_point_id(question_id)]
            )
        )
        return True
    except Exception as e:
        print(f"Erreur lors de la suppression de la question {question_id} de Qdrant: {e}")
        return False


async def search_questions_in_qdrant(
    query_embedding: List[float],
    k: int = 5,
    document_id: int = None,
    collection_name: str = None
) -> List[Dict]:
    """
    Recherche des questions similaires dans Qdrant.
    Retourne les k questions les plus pertinentes avec leur score de similarité.
    """
    if collection_name is None:
        collection_name = f"{QUESTIONS_COLLECTION_PREFIX}-{MISTRAL_EMBED_MODEL}-{MISTRAL_EMBED_DIMENSION}"

    try:
        query_filter = None
        if document_id is not None:
            query_filter = models.Filter(
                must=[
                    models.FieldCondition(
                        key="document_id",
                        match=models.MatchValue(value=str(document_id))
                    )
                ]
            )

        results = await asyncio.to_thread(
            qdrant_client.query_points,
            collection_name=collection_name,
            query=query_embedding,
            limit=k,
            query_filter=query_filter,
            with_payload=True,
            with_vectors=False
        )

        return [
            {
                "question_id": int(point.payload.get("question_id")),
                "content": point.payload.get("content"),
                "main_answer": point.payload.get("main_answer"),
                "document_id": point.payload.get("document_id"),
                "similarity": point.score,
                "metadata": point.payload.get("metadata", {})
            }
            for point in results.points
        ]
    except Exception as e:
        print(f"Erreur lors de la recherche dans Qdrant: {e}")
        return []


async def get_all_questions_for_indexing() -> List[Dict]:
    """
    Récupère toutes les questions de la base MySQL avec leur réponse principale.
    """
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT
                    q.question_id,
                    q.content,
                    GROUP_CONCAT(DISTINCT tc.document_id) as document_ids,
                    q.status,
                    q.difficulty_level,
                    q.created_at,
                    qa.content as main_answer
                FROM text_questions q
                LEFT JOIN text_question_answers qa ON q.question_id = qa.question_id AND qa.is_correct = TRUE
                LEFT JOIN text_question_chunks qc ON q.question_id = qc.question_id
                LEFT JOIN text_chunks tc ON qc.chunk_id = tc.id
                WHERE q.status IN ('generated', 'validated', 'pending')
                GROUP BY q.question_id, q.content, q.status, q.difficulty_level, q.created_at, qa.content
            """)
            rows = await cur.fetchall()

            return [
                {
                    "question_id": row[0],
                    "content": row[1],
                    "document_id": row[2].split(",")[0] if row[2] else None,
                    "document_ids": row[2].split(",") if row[2] else [],
                    "status": row[3],
                    "difficulty_level": row[4],
                    "created_at": row[5],
                    "main_answer": row[6] if row[6] else None
                }
                for row in rows
            ]

# ============================================================================
# FONCTIONS DE GESTION DES SESSIONS DE QUESTIONS
# ============================================================================

async def create_question_session(
    title: str,
    description: str,
    document_id: int,
    created_by: int = None
) -> int:
    """Crée une nouvelle session de questions et retourne son ID."""
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO question_sessions (title, description, document_id, created_by)
                VALUES (%s, %s, %s, %s)
                """,
                (title, description, document_id, created_by)
            )
            return cur.lastrowid


async def update_question_session(
    session_id: int,
    title: str = None,
    description: str = None
) -> bool:
    """Met à jour le titre et/ou la description d'une session."""
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            updates = []
            params = []
            if title is not None:
                updates.append("title = %s")
                params.append(title)
            if description is not None:
                updates.append("description = %s")
                params.append(description)
            if not updates:
                return False
            params.append(session_id)
            query = f"UPDATE question_sessions SET {', '.join(updates)} WHERE session_id = %s"
            await cur.execute(query, params)
            return cur.rowcount > 0


async def delete_question_session(session_id: int) -> bool:
    """Supprime une session et toutes ses questions associées."""
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM question_sessions WHERE session_id = %s", (session_id,))
            return cur.rowcount > 0


async def get_question_sessions(
    document_id: int = None,
    created_by: int = None
) -> List[Dict]:
    """Récupère toutes les sessions (optionnellement filtrées par document ou utilisateur)."""
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            query = """
                SELECT session_id, title, description, document_id, created_by, created_at, updated_at
                FROM question_sessions
            """
            params = []
            if document_id is not None:
                query += " WHERE document_id = %s"
                params.append(document_id)
            if created_by is not None:
                if document_id is not None:
                    query += " AND created_by = %s"
                else:
                    query += " WHERE created_by = %s"
                params.append(created_by)
            query += " ORDER BY created_at DESC"
            await cur.execute(query, params)
            rows = await cur.fetchall()
            return [
                {
                    "session_id": row[0],
                    "title": row[1],
                    "description": row[2],
                    "document_id": row[3],
                    "created_by": row[4],
                    "created_at": row[5],
                    "updated_at": row[6]
                }
                for row in rows
            ]


async def get_question_session_by_id(session_id: int) -> Optional[Dict]:
    """Récupère une session par son ID avec ses questions ordonnées."""
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            # Récupérer la session
            await cur.execute(
                "SELECT session_id, title, description, document_id, created_by, created_at, updated_at FROM question_sessions WHERE session_id = %s",
                (session_id,)
            )
            session_row = await cur.fetchone()
            if not session_row:
                return None

            # Récupérer les questions de la session (ordonnées)
            await cur.execute(
                """
                SELECT q.question_id, q.content, qsq.order_index
                FROM question_session_questions qsq
                JOIN text_questions q ON qsq.question_id = q.question_id
                WHERE qsq.session_id = %s
                ORDER BY qsq.order_index
                """,
                (session_id,)
            )
            questions = await cur.fetchall()

            return {
                "session_id": session_row[0],
                "title": session_row[1],
                "description": session_row[2],
                "document_id": session_row[3],
                "created_by": session_row[4],
                "created_at": session_row[5],
                "updated_at": session_row[6],
                "questions": [
                    {
                        "question_id": q[0],
                        "content": q[1],
                        "order_index": q[2]
                    }
                    for q in questions
                ]
            }


async def add_questions_to_session(
    session_id: int,
    question_ids: List[int]
) -> bool:
    """Ajoute des questions à une session (à la fin de la liste)."""
    if not question_ids:
        return False

    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            # Récupérer l'order_index maximal actuel
            await cur.execute(
                "SELECT MAX(order_index) FROM question_session_questions WHERE session_id = %s",
                (session_id,)
            )
            max_order = await cur.fetchone()
            next_order = (max_order[0] or 0) + 1

            # Insérer les nouvelles questions
            data = [
                (session_id, qid, next_order + i)
                for i, qid in enumerate(question_ids)
            ]
            await cur.executemany(
                """
                INSERT INTO question_session_questions (session_id, question_id, order_index)
                VALUES (%s, %s, %s)
                """,
                data
            )
            return cur.rowcount > 0


async def update_session_questions_order(
    session_id: int,
    ordered_question_ids: List[int]
) -> bool:
    """
    Met à jour l'ordre des questions dans une session.
    Valide que toutes les questions existent dans la base.
    """
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            # Récupérer toutes les questions de la session actuelle
            await cur.execute(
                "SELECT question_id FROM question_session_questions WHERE session_id = %s",
                (session_id,)
            )
            current_questions = [row[0] for row in await cur.fetchall()]

            # Vérifier que ordered_question_ids est un sous-ensemble de current_questions
            if not set(ordered_question_ids).issubset(set(current_questions)):
                return False

            # Mettre à jour l'ordre
            for order_index, question_id in enumerate(ordered_question_ids):
                await cur.execute(
                    """
                    UPDATE question_session_questions
                    SET order_index = %s
                    WHERE session_id = %s AND question_id = %s
                    """,
                    (order_index, session_id, question_id)
                )
            return True


async def remove_questions_from_session(
    session_id: int,
    question_ids: List[int]
) -> bool:
    """Supprime des questions d'une session."""
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM question_session_questions
                WHERE session_id = %s AND question_id IN %s
                """,
                (session_id, tuple(question_ids))
            )
            return cur.rowcount > 0


async def validate_question_ids_exist(question_ids: List[int]) -> bool:
    """
    Vérifie que toutes les questions dans la liste existent dans text_questions.
    """
    if not question_ids:
        return True
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM text_questions WHERE question_id IN %s",
                (tuple(question_ids),)
            )
            count = await cur.fetchone()
            return count[0] == len(question_ids)

# ============================================================================
# FONCTIONS SUPPLÉMENTAIRES POUR LA GESTION DES QUESTIONS AVEC QDRANT
# ============================================================================

async def insert_question(
    content: str,
    status: str = "generated",
    difficulty_level: int = None,
    created_by: int = None,
    document_id: int = None,
    answers: Optional[List[Dict]] = None
) -> int:
    """
    Insère une nouvelle question et ses réponses, et l'indexe dans Qdrant.
    """
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            # Insérer la question
            await cur.execute(
                """
                INSERT INTO text_questions (content, status, difficulty_level, created_by, document_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (content, status, difficulty_level, created_by, document_id)
            )
            question_id = cur.lastrowid

            # Insérer les réponses si fournies
            if answers:
                for answer in answers:
                    await cur.execute(
                        """
                        INSERT INTO text_question_answers (question_id, content, is_correct, created_by)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (question_id, answer.get("content"), answer.get("is_correct", False), created_by)
                    )

            # Récupérer la réponse principale (is_correct=True)
            main_answer = None
            if answers:
                for answer in answers:
                    if answer.get("is_correct"):
                        main_answer = answer.get("content")
                        break

            # Indexer dans Qdrant
            await index_question_in_qdrant(
                question_id=question_id,
                content=content,
                main_answer=main_answer,
                document_id=document_id
            )

            return question_id


async def create_question_from_session_proposal(
    content: str,
    answer: Optional[str] = None,
    document_id: int = None,
    created_by: int = None,
    source_question_id: int = None,
    num_page: int = None,
    model: str = "",
) -> int:
    """
    Insère en base une question issue d'une proposition de session (créée ou adaptée
    par l'agent), avec sa réponse de référence, et l'indexe dans Qdrant.

    La question est reliée à un chunk afin d'apparaître dans la liste des questions
    du document : celui de la question source si fournie, sinon un chunk de la page
    demandée (num_page), sinon le premier chunk du document.

    Returns:
        int: L'identifiant de la question insérée (question_id).
    """
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            # 1. Déterminer le chunk auquel rattacher la question
            chunk_id = None
            if source_question_id:
                await cur.execute(
                    "SELECT chunk_id FROM text_question_chunks WHERE question_id = %s LIMIT 1",
                    (source_question_id,)
                )
                row = await cur.fetchone()
                if row:
                    chunk_id = row[0]
            if chunk_id is None and document_id is not None and num_page is not None:
                await cur.execute(
                    """
                    SELECT id FROM text_chunks
                    WHERE document_id = %s AND num_page = %s
                    ORDER BY position_in_page ASC
                    LIMIT 1
                    """,
                    (document_id, num_page)
                )
                row = await cur.fetchone()
                if row:
                    chunk_id = row[0]
            if chunk_id is None and document_id is not None:
                await cur.execute(
                    """
                    SELECT id FROM text_chunks
                    WHERE document_id = %s
                    ORDER BY num_page ASC, position_in_page ASC
                    LIMIT 1
                    """,
                    (document_id,)
                )
                row = await cur.fetchone()
                if row:
                    chunk_id = row[0]

            # 2. Insérer la question
            await cur.execute(
                """
                INSERT INTO text_questions (content, status, difficulty_level, created_by, model)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (content, "generated", 3, created_by, model or None)
            )
            question_id = cur.lastrowid

            # 3. Lier la question au chunk si on en a un
            if chunk_id is not None:
                await cur.execute(
                    "INSERT INTO text_question_chunks (question_id, chunk_id) VALUES (%s, %s)",
                    (question_id, str(chunk_id))
                )

            # 4. Insérer la réponse de référence si fournie
            if answer:
                await cur.execute(
                    """
                    INSERT INTO text_question_answers (question_id, content, is_correct, created_by)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (question_id, answer, True, created_by)
                )

            # 5. Indexer la question dans Qdrant (document_id en chaîne, comme le filtre de recherche)
            await index_question_in_qdrant(
                question_id=question_id,
                content=content,
                main_answer=answer,
                document_id=str(document_id) if document_id is not None else None
            )

            return question_id


async def delete_question(question_id: int) -> bool:
    """
    Supprime une question et ses réponses de MySQL et de Qdrant.
    """
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            try:
                # Supprimer les réponses associées
                await cur.execute(
                    "DELETE FROM text_question_answers WHERE question_id = %s",
                    (question_id,)
                )

                # Supprimer la question
                await cur.execute(
                    "DELETE FROM text_questions WHERE question_id = %s",
                    (question_id,)
                )

                # Supprimer de Qdrant
                await delete_question_from_qdrant(question_id)

                return cur.rowcount > 0
            except Exception as e:
                print(f"Erreur lors de la suppression de la question {question_id}: {e}")
                return False


async def delete_question_answer(answer_id: int) -> bool:
    """
    Supprime une réponse et met à jour Qdrant si c'était la réponse principale.
    """
    async with await get_db_connection() as conn:
        async with conn.cursor() as cur:
            # Récupérer la question et la réponse
            await cur.execute(
                "SELECT question_id, is_correct FROM text_question_answers WHERE answer_id = %s",
                (answer_id,)
            )
            row = await cur.fetchone()
            if not row:
                return False

            question_id, is_correct = row

            # Supprimer la réponse
            await cur.execute(
                "DELETE FROM text_question_answers WHERE answer_id = %s",
                (answer_id,)
            )

            # Si c'était la réponse principale, mettre à jour Qdrant
            if is_correct:
                # Récupérer la nouvelle réponse principale (si elle existe)
                await cur.execute(
                    "SELECT content FROM text_question_answers WHERE question_id = %s AND is_correct = TRUE LIMIT 1",
                    (question_id,)
                )
                new_main_answer = await cur.fetchone()

                # Récupérer le contenu de la question
                await cur.execute(
                    "SELECT content FROM text_questions WHERE question_id = %s",
                    (question_id,)
                )
                question_row = await cur.fetchone()
                if not question_row:
                    return False

                # Mettre à jour Qdrant
                await index_question_in_qdrant(
                    question_id=question_id,
                    content=question_row[0],
                    main_answer=new_main_answer[0] if new_main_answer else None
                )

            return True
