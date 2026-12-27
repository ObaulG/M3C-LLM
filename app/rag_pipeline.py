"""Pipeline RAG fonctionnel (sans classe) basé sur AtomicAgents.

Les appels LLM (simple et RAG) créent un agent AtomicAgents à la demande via
les factories de app/agents/rag_agent.py, qui chargent le prompt système depuis
app/agents/prompts/llm.yaml. La création de l'embedding du prompt est déléguée
au router des embedders (app/embedders/router.py).
"""
import time
import logging
from dataclasses import dataclass
from typing import Dict, Optional, List, Literal

from atomic_agents import BasicChatInputSchema, BasicChatOutputSchema
from atomic_agents.context import ChatHistory
from pydantic import BaseModel, Field
import rank_bm25
import database

from database import get_resource_basic_metadata, get_db_connection, \
    get_resource_id_from_document_id

try:
    from chunking_strategies import content_collection_name
except ImportError:
    from app.chunking_strategies import content_collection_name

try:
    from app.agents.rag_agent import get_rag_agent, get_llm_agent, RAGRequestInput
    from app.embedders.router import create_prompt_embedding, get_prompt_embedder
    from app.pricing import compute_cost_eur, usage_from_mistral_completion
except ImportError:
    from agents.rag_agent import get_rag_agent, get_llm_agent, RAGRequestInput
    from embedders.router import create_prompt_embedding, get_prompt_embedder
    from pricing import compute_cost_eur, usage_from_mistral_completion

logger = logging.getLogger(__name__)

# Listes des modèles (déjà définies)
# 5 modèles Mistral principaux, identifiants versionnés officiels
# (cf. fiches docs.mistral.ai, politique de cycle de vie : éviter les alias -latest)
MISTRAL_MODELS = [
    "ministral-3b-2512", "ministral-8b-2512", "ministral-14b-2512",
    "mistral-small-2603", "mistral-large-4"
]
#GEMINI_MODELS = [
#    "gemini-2.5-flash-lite", "gemini-2.5-flash", "gemma-3-1b", "gemma-3-2b",
#    "gemma-3-4b", "gemma-3-12b", "gemma-3-27b", "gemini-2.5-flash-live", "gemini-2.0-flash-live"
#]
GEMINI_MODELS = []
OLLAMA_MODELS = ["ministral-3:3b","llama3.2:1b", "llama3.2:3b", "qwen3.5:0.8b", "qwen3.5:2b", "qwen3.5:4b"]

# En effectuant le RAG avec k documents, on multiplie le nombre de documents
# à collecter avant de les reclasser
RAG_RERANK_NDOCS_COEFF = 8.0


class RetrievalResult(BaseModel):
    """Modèle Pydantic pour décrire le résultat d'une requête RAG."""
    response: str
    model_used: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    error: Optional[str] = None


class RAGSource(BaseModel):
    """Modèle pour une source de document"""
    content: str = Field(..., description="Contenu du document")
    score_cossim: Optional[float] = Field(default=None, description="Score de similarité cosinus obtenu")
    score_bm25: Optional[float] = Field(default=None, description="Score BM25 obtenu")
    metadata: dict = Field(..., description="Métadonnées du document (titre, source, etc.)")


@dataclass
class LLMResponse:
    """Réponse d'un LLM, quel que soit le fournisseur.

    Expose les attributs `content` et `usage_metadata` consommés par l'API,
    dans la même forme que ceux du message LangChain utilisé auparavant :
    usage_metadata = {"input_tokens", "output_tokens", "total_tokens"}.
    """
    content: str
    usage_metadata: Optional[dict] = None


def get_provider_for_model(model: str) -> str:
    """Retourne le fournisseur ("mistral", "google" ou "ollama") d'un modèle."""
    if model in MISTRAL_MODELS:
        return "mistral"
    if model in GEMINI_MODELS:
        return "google"
    return "ollama"


async def query_simple(prompt: str,
                       model: str,
                       api_key: Optional[str] = None,
                       chat_history: Optional[list] = None,
                       **kwargs) -> tuple[LLMResponse, float, float, Optional[dict]]:
    """Interroge un LLM avec un prompt et retourne sa réponse avec le temps de traitement.

    L'agent AtomicAgents (prompt "default" de agents/prompts/llm.yaml) est créé
    à la demande pour cet appel.

    Args:
        prompt (str): The input text or instruction to send to the language model.
        model (str): The identifier or name of the language model to use for the query.
        api_key (str, optional): Clé API personnelle de l'utilisateur.
        chat_history (list, optional): Historique de messages {"role", "content"}.
        **kwargs: Arguments supplémentaires ignorés (compatibilité).

    Returns:
        tuple[LLMResponse, float, float, Optional[dict]]:
            - LLMResponse: The response object returned by the language model.
            - float: The processing time (in seconds) taken by the LLM to generate the response.
            - float: The estimated energy consumption of the LLM request (local only) in Wh.
            - dict: Consommation réelle et coût estimé de la requête
              ({input_tokens, cached_tokens, output_tokens, cost_eur, cost_detail}),
              ou None si aucune information d'usage n'est disponible.
    """
    history = ChatHistory()
    for message in chat_history or []:
        role = message.get("role", "user")
        content = message.get("content", "")
        if role == "assistant":
            history.add_message(role, BasicChatOutputSchema(chat_message=content))
        else:
            history.add_message(role, BasicChatInputSchema(chat_message=content))
    agent = get_llm_agent(
        model,
        provider=get_provider_for_model(model),
        api_key=api_key,
        history=history,
    )
    return await _run_agent(model, agent, BasicChatInputSchema(chat_message=prompt))


async def query_rag(prompt: str,
                    model: str,
                    reranking: Optional[str] = None,
                    context: Optional[str] = None,
                    sources: Optional[List[RAGSource]] = None,
                    k: int = 3,
                    specified_document_id: Optional[int] = None,
                    chunking_strategy_id: Optional[int] = None,
                    api_key: Optional[str] = None,
                    embedder_name: Optional[str] = None,
                    **kwargs) -> tuple[LLMResponse, List[RAGSource], float, Optional[float], Optional[dict]]:
    """Interroge un LLM en mode RAG : retrieval des chunks puis génération.

    Si `context` et `sources` ne sont pas fournis, le prétraitement (embedding
    du prompt, retrieval Qdrant, reranking optionnel) est exécuté d'abord.
    L'agent RAG (prompt "rag" de agents/prompts/llm.yaml) est créé à la demande.
    Si specified_document_id existe, le RAG n'opère que sur les chunks de ce
    document. Si chunking_strategy_id existe, seuls les chunks produits par
    cette stratégie sont retrievés.
    """
    logger.debug("query_rag")
    if context is None or sources is None:
        logger.debug("before rag_preprocess")
        context, sources = await rag_preprocess(
            prompt, reranking, k, specified_document_id,
            chunking_strategy_id=chunking_strategy_id,
            api_key=api_key,
            embedder_name=embedder_name,
        )
        logger.debug("preprocess done")
    agent = get_rag_agent(
        model,
        provider=get_provider_for_model(model),
        api_key=api_key,
    )
    answer, total_time, consumed_energy_Wh, usage_info = await _run_agent(
        model, agent, RAGRequestInput(question=prompt, context=context)
    )
    logger.debug(answer)
    return answer, sources, total_time, consumed_energy_Wh, usage_info


async def _run_agent(model: str, agent, user_input) -> tuple[LLMResponse, float, float, Optional[dict]]:
    """Exécute un agent AtomicAgents et mesure temps, énergie GPU et consommation.

    Extrait la consommation réelle (tokens d'entrée, en cache, de sortie) fournie
    par le fournisseur via la completion brute (_raw_response), et calcule le
    coût estimé de la requête en euros à partir de la grille tarifaire de
    config/models/models.csv.
    """
    logger.debug("calling %s", model)
    consumed_energy = 0
    start = time.time()
    track_gpu_energy = model in OLLAMA_MODELS
    if track_gpu_energy:
        try:
            import pynvml
            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            start_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption(handle)
        except Exception as e:
            logger.warning("Monitoring GPU indisponible: %s", e)
            track_gpu_energy = False

    try:
        response = await agent.run_async(user_input)
        logger.debug(response)
    except Exception as e:
        logger.error("Exception: %s", e)
        raise

    elapsed_time = time.time() - start
    logger.debug("finished in %s", elapsed_time)
    if track_gpu_energy:
        try:
            consumed_energy = (pynvml.nvmlDeviceGetTotalEnergyConsumption(handle) - start_energy)/(1000*3600)
            logger.debug("Énergie GPU: %s Wh", consumed_energy)
        except Exception as e:
            logger.warning("Lecture énergie GPU impossible: %s", e)

    raw_completion = getattr(response, "_raw_response", None)
    usage_info = _extract_usage_and_cost(model, raw_completion)
    answer = LLMResponse(
        content=response.chat_message,
        usage_metadata=_build_usage_metadata(usage_info),
    )
    return answer, elapsed_time, consumed_energy, usage_info


async def retrieve_top_k_chunks_from_db(prompt_embeddings: List[float],
                                        collection_name: str,
                                        k: int = 3,
                                        specified_document_id: Optional[int] = None,
                                        chunking_strategy_id: Optional[int] = None) -> List[RAGSource]:
    """
    Recherche les k chunks les plus pertinents dans la base de données Qdrant,
    en utilisant la similarité cosinus entre les embeddings.

    Args:
        prompt_embeddings (List[float]): Embeddings du prompt.
        collection_name (str): Collection Qdrant à interroger (déduite de
            l'embedder utilisé pour les prompts).
        k (int): Nombre de chunks à retourner.
        specified_document_id (int): Filtre optionnel par document.
        chunking_strategy_id (int): Filtre optionnel par stratégie de chunking
            (champ "strategy_id" du payload des points Qdrant).

    Returns:
        List[RAGSource]: Liste des chunks triés par pertinence.
    """
    logger.debug(f"retrieve_top_k_chunks_from_db" + f"on document {specified_document_id}" if specified_document_id else "")

    # voir app/indexing/services.py, fonction process_pdf_indexing_job etape 5
    logger.debug(collection_name)
    results = await database.get_top_k_similar_chunks_qdrant(embedding=prompt_embeddings,
                                                             collection_name=collection_name,
                                                             k=k,
                                                             specified_document_id=specified_document_id,
                                                             chunking_strategy_id=chunking_strategy_id)

    # les données principales à transmettre sont toutes déjà présentes dans les points stockés dans la collection
    # Qdrant. Dans le cas où on en voudrait plus, il faudra requêter la DB MySQL dans la table values.

    rag_sources = []
    for row in results:
        metadata = {
            "chunk_id": row["chunk_id"],
            "document_id": row["document_id"],
            "num_page": row["num_page"],
            "position_in_page": row["position_in_page"],
            "token_count": row["token_count"],
            "strategy_id": row.get("strategy_id"),
        }
        if row["metadata"]:
            metadata.update(row["metadata"])

        # on va requêter MySQL pour récupérer le nom, l'auteur et la date
        # pour éviter un aller-retour supplémentaire avec l'utilisateur
        async with await get_db_connection() as conn:
            # il faut d'abord récupérer le resource id correspondant à ce document_id
            resource_id = await get_resource_id_from_document_id(conn, metadata["document_id"])
            document_data_dict = await get_resource_basic_metadata(conn, resource_id)
            metadata.update(document_data_dict)
            metadata["resource_id"] = resource_id

        rag_source = RAGSource(
            content=row["content"],
            score_cossim=row["similarity"],
            score_bm25=None,
            metadata=metadata
        )
        rag_sources.append(rag_source)
    return rag_sources


def build_rag_context(sources: List[RAGSource]) -> str:
    """Formate les sources en contexte numéroté pour l'agent RAG.

    Le prompt système (instructions de réponse et de citation) est porté par
    l'agent (agents/prompts/llm.yaml) ; ce contexte est transmis dans le
    message utilisateur avec la question.
    """
    chunk_lines = [f"[Document {i}] : {sources[i].content}" for i in range(len(sources))]
    return "\n".join(chunk_lines)


def rerank(sources: List[RAGSource],
           query: str,
           k: int = 4,
           method: Literal["bm25", "bm25+"] = "bm25",
           k1: float = 1.5,
           b: float = 0.75,
           delta: float = 0.5
           ):
    """
    Réorganise une liste de sources de documents selon leur pertinence par rapport à une requête,
    en utilisant BM25 ou BM25+ pour le reranking.
    Note : les scores obtenus sont stockés dans la clef score_bm25.
    sources est retriée **en place**.
    Args:
        sources: Liste de RAGSource à reranker. Chaque source doit contenir un champ `content`.
        query: Requête utilisateur pour laquelle calculer la pertinence.
        k: Nombre de résultats les plus pertinents à retourner. Par défaut, 4.
        method: Méthode de reranking ("bm25" ou "bm25+"). Par défaut, "bm25".
        k1: Paramètre de saturation de terme pour BM25/BM25+. Par défaut, 1.5.
        b: Paramètre de pondération de la longueur du document. Par défaut, 0.75.
        delta: Paramètre spécifique à BM25+ pour ajuster la normalisation de longueur.
               Par défaut, 0.5.
    """
    if not sources:
        return

    # Extraire les contenus textuels
    corpus = [source.content for source in sources]
    tokenized_corpus = [content.split() for content in corpus]
    tokenized_query = query.split()

    # Choisir la méthode de reranking
    if method == "bm25":
        model = rank_bm25.BM25Okapi(tokenized_corpus, k1=k1, b=b)
    elif method == "bm25+":
        model = rank_bm25.BM25Plus(tokenized_corpus, k1=k1, b=b, delta=delta)
    else:
        logger.error(f"Méthode de reranking non supportée : {method}. Utilise 'bm25' ou 'bm25+'.")
        return

    # Calculer les scores
    scores = model.get_scores(tokenized_query)

    # Mettre à jour les scores des sources.
    # Note : score_bm25 reçoit ici un np.float64, qui doit être converti en float
    for i, source in enumerate(sources):
        source.score_bm25 = float(scores[i])

    # Trier par score décroissant
    sources.sort(key=lambda x: x.score_bm25, reverse=True)

    return


async def rag_preprocess(prompt: str,
                         reranking: Optional[str],
                         k: int = 3,
                         specified_document_id: Optional[int] = None,
                         chunking_strategy_id: Optional[int] = None,
                         api_key: Optional[str] = None,
                         embedder_name: Optional[str] = None) -> tuple[str, List[RAGSource]]:
    """
    Établit les étapes préliminaires du RAG :
    1. Transforme le prompt en embeddings (via le router des embedders).
    2. Recherche les chunks les plus pertinents dans Qdrant.
    3. Rerank optionnel pour garder k chunks.

    Args:
        prompt (str): Le texte du prompt.
        reranking (str): opération optionnelle de reranking ("bm25", "bm25+").
        k (int): Nombre de chunks à retourner.
        specified_document_id (int): si spécifié, ne retrieval que ce document.
        chunking_strategy_id (int): si spécifié, seuls les chunks de cette
            stratégie sont retrievés (permet de comparer des stratégies).
        api_key (str): clé API optionnelle pour l'embedder.
        embedder_name (str): nom de l'embedder (défaut si None).

    Returns:
        tuple[str, List[RAGSource]]: (contexte formaté pour l'agent RAG, sources).
    """
    logger.debug("rag_preprocess")

    try:
        # 1. Transforme le prompt en embeddings
        embedder = get_prompt_embedder(embedder_name, api_key)
        prompt_embeddings = create_prompt_embedding(prompt, embedder=embedder)
        collection_name = content_collection_name(embedder.name, embedder.dimension)
        # 2. Recherche les k*coeff chunks les plus pertinents
        top_k_chunks = await retrieve_top_k_chunks_from_db(
            prompt_embeddings,
            collection_name,
            RAG_RERANK_NDOCS_COEFF * k,
            specified_document_id,
            chunking_strategy_id=chunking_strategy_id,
        )
        # 3. Reranking pour garder k chunks
        logger.debug("reranking: {}".format(reranking))
        if reranking:
            rerank(top_k_chunks, prompt, k, method=reranking)
        logger.debug("reranking done")
        sources = top_k_chunks[:k]
        return build_rag_context(sources), sources
    except Exception as e:
        raise ValueError(f"Erreur lors du prétraitement RAG : {e}")


async def rag_preprocess_multi_strategies(prompt: str,
                                          chunking_strategy_ids: List[int],
                                          reranking: Optional[str] = None,
                                          k: int = 3,
                                          specified_document_id: Optional[int] = None,
                                          api_key: Optional[str] = None,
                                          embedder_name: Optional[str] = None) -> Dict[int, tuple[str, List[RAGSource]]]:
    """
    Exécute le prétraitement RAG (retrieval) indépendamment pour chaque
    stratégie de chunking demandée, afin de pouvoir les comparer.

    Args:
        prompt (str): Le texte du prompt.
        chunking_strategy_ids (List[int]): Stratégies de chunking à comparer.
        reranking (str): méthode de reranking optionnelle ("bm25", "bm25+").
        k (int): Nombre de chunks à retourner par stratégie.
        specified_document_id (int): filtre optionnel par document.
        api_key (str): clé API optionnelle pour l'embedder.
        embedder_name (str): nom de l'embedder (défaut si None).

    Returns:
        Dict[int, tuple[str, List[RAGSource]]]: pour chaque strategy_id,
        le (contexte formaté, sources) obtenu avec cette stratégie.
    """
    import asyncio
    embedder = get_prompt_embedder(embedder_name, api_key)
    prompt_embeddings = create_prompt_embedding(prompt, embedder=embedder)
    collection_name = content_collection_name(embedder.name, embedder.dimension)

    async def _one_strategy(strategy_id: int) -> tuple[int, tuple[str, List[RAGSource]]]:
        top_k_chunks = await retrieve_top_k_chunks_from_db(
            prompt_embeddings,
            collection_name,
            RAG_RERANK_NDOCS_COEFF * k,
            specified_document_id,
            chunking_strategy_id=strategy_id,
        )
        if reranking:
            rerank(top_k_chunks, prompt, k, method=reranking)
        sources = top_k_chunks[:k]
        return strategy_id, (build_rag_context(sources), sources)

    results = await asyncio.gather(*[_one_strategy(sid) for sid in chunking_strategy_ids])
    return dict(results)


async def query_rag_compare_strategies(prompt: str,
                                       model: str,
                                       chunking_strategy_ids: List[int],
                                       reranking: Optional[str] = None,
                                       k: int = 3,
                                       specified_document_id: Optional[int] = None,
                                       api_key: Optional[str] = None,
                                       embedder_name: Optional[str] = None,
                                       **kwargs) -> List[dict]:
    """
    Compare plusieurs stratégies de chunking sur la même question :
    pour chaque stratégie, récupère les chunks de cette stratégie uniquement,
    puis génère une réponse avec le modèle via un agent RAG créé à la demande.

    Args:
        prompt (str): La question de l'utilisateur.
        model (str): Le modèle LLM à utiliser (identique pour toutes les stratégies).
        chunking_strategy_ids (List[int]): Stratégies de chunking à comparer.
        reranking (str): méthode de reranking optionnelle.
        k (int): Nombre de chunks par stratégie.
        specified_document_id (int): filtre optionnel par document.
        api_key (str): clé API optionnelle.
        embedder_name (str): nom de l'embedder (défaut si None).

    Returns:
        List[dict]: une entrée par stratégie, avec les clés
        strategy_id, answer, sources, total_time, consumed_energy_Wh, usage_info.
    """
    import asyncio
    preprocessed = await rag_preprocess_multi_strategies(
        prompt, chunking_strategy_ids, reranking, k, specified_document_id,
        api_key=api_key, embedder_name=embedder_name,
    )

    async def _one_strategy(strategy_id: int) -> dict:
        context, sources = preprocessed[strategy_id]
        agent = get_rag_agent(
            model,
            provider=get_provider_for_model(model),
            api_key=api_key,
        )
        answer, total_time, consumed_energy_Wh, usage_info = await _run_agent(
            model, agent, RAGRequestInput(question=prompt, context=context)
        )
        return {
            "strategy_id": strategy_id,
            "answer": answer,
            "sources": sources,
            "total_time": total_time,
            "consumed_energy_Wh": consumed_energy_Wh,
            "usage_info": usage_info,
        }

    return await asyncio.gather(*[_one_strategy(sid) for sid in chunking_strategy_ids])


def _build_usage_metadata(usage_info: Optional[dict]) -> Optional[dict]:
    """Construit le usage_metadata au format {"input_tokens", "output_tokens", "total_tokens"}."""
    if not usage_info:
        return None
    input_tokens = usage_info.get("input_tokens") or 0
    output_tokens = usage_info.get("output_tokens") or 0
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def _extract_usage_and_cost(model: str, raw_completion) -> Optional[dict]:
    """
    Extrait la consommation réelle de la completion brute renvoyée par le
    fournisseur (tokens d'entrée, en cache et de sortie) et calcule le coût
    estimé en euros pour le modèle donné. Retourne None si aucune
    information d'usage n'est disponible.
    """
    try:
        usage = usage_from_mistral_completion(raw_completion)
        if usage is None:
            return None
        cost_detail = compute_cost_eur(
            model,
            input_tokens=usage["input_tokens"],
            cached_tokens=usage["cached_tokens"],
            output_tokens=usage["output_tokens"],
        )
        usage_info = {
            "input_tokens": usage["input_tokens"],
            "cached_tokens": usage["cached_tokens"],
            "output_tokens": usage["output_tokens"],
            "usage_source": "api",
        }
        if cost_detail is not None:
            usage_info["cost_eur"] = cost_detail["total_eur"]
            usage_info["cost_detail"] = cost_detail
        return usage_info
    except Exception as e:
        logger.error("Extraction usage/coût impossible: %s", e)
        return None
