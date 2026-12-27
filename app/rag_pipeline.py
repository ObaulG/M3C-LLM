import time
import logging
from dataclasses import dataclass
from typing import Dict, Optional, List, Literal, Union

from atomic_agents import BasicChatInputSchema, BasicChatOutputSchema
from atomic_agents.context import ChatHistory
from pydantic import BaseModel, Field
import rank_bm25
import database

from app.embedders.BaseEmbedder import BaseEmbedder
from database import ensure_qdrant_collection, get_resource_basic_metadata, get_db_connection, \
    get_resource_id_from_document_id, get_chunk_embeddings_with_metadata_qdrant
from embedders import get_embedder_instance

try:
    from chunking_strategies import content_collection_name
except ImportError:
    from app.chunking_strategies import content_collection_name

try:
    from app.agents.chat_agent import get_chat_agent
    from app.agents.instructor_factory import create_client
    from app.pricing import compute_cost_eur, usage_from_mistral_completion
except ImportError:
    from agents.chat_agent import get_chat_agent
    from agents.instructor_factory import create_client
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

class RAGPipeline:

    RAG_template = """
### Contexte
Votre tâche est de répondre aux questions de manière précise, claire et détaillée en vous basant sur les informations fournies dans les extraits de documents ci-dessous.

### Extraits de documents
{context}

### Instructions
1. Utilisez uniquement les informations fournies dans les extraits de documents pour répondre à la question.
2. Si la réponse ne peut pas être déduite des extraits, répondez : "Je n'ai pas assez d'informations pour répondre à cette question."
3. Répondez de manière concise et structurée.
4. Citez les sources des informations utilisées en mentionnant les identifiants des extraits (par exemple, "Source : [Document 1, Page 2]").

### Question
{question}

### Réponse
"""

    def __init__(self,
                 load_local:bool = False,
                 embedder_name: Optional[str] = None):
        """
        Initialise le pipeline RAG v1
        
        Args:
            load_local: Si True, charge les modèles locaux Ollama
            embedder_name: le nom de l'embedder à utiliser. Si non fourni, charge l'embedder par défaut
        """
        logger.info("\n" + "=" * 60)
        logger.info("INITIALISATION RAG v1 (BASIQUE)")
        logger.info("=" * 60)
        self.dict_clients: dict[str, object] = {}
        self._init_llm_clients(load_local=load_local)
        
        self.embedder = get_embedder_instance(embedder_name)

        # En effectuant le RAG avec k documents,
        # on multiplie le nombre de documents à collecter
        # avant de les reclasser
        self.rag_rerank_ndocs_coeff = 8.0
        logger.info("\n" + "=" * 60)
        logger.info("Système RAG basique initialisé...")
        logger.info("=" * 60 + "\n")


    async def query_simple(self,
                           prompt: str,
                           model: str,
                           api_key: Optional[str] = None,
                           **kwargs) -> tuple[LLMResponse, float, float, Optional[dict]]:
        """Asynchronously queries a language model (LLM) with a given prompt and returns its response along with processing time.

        Args:
            prompt (str): The input text or instruction to send to the language model.
            model (str): The identifier or name of the language model to use for the query.
            **kwargs: Additional keyword arguments to pass to the LLM invocation method.
                      These can include parameters like temperature, max_tokens, etc.

        Returns:
            tuple[LLMResponse, float, float, Optional[dict]]:
                - LLMResponse: The response object returned by the language model.
                - float: The processing time (in seconds) taken by the LLM to generate the response.
                - float: The estimated energy consumption of the LLM request (local only) in Wh.
                - dict: Consommation réelle et coût estimé de la requête
                  ({input_tokens, cached_tokens, output_tokens, cost_eur, cost_detail}),
                  ou None si aucune information d'usage n'est disponible.
        """
        # Si chat_history est fourni, construire la liste complète des messages

        #print(prompt)
        if 'chat_history' in kwargs and kwargs['chat_history']:
            messages = kwargs.pop('chat_history')
            messages.append({"role": "user", "content": prompt})
            answer, total_time, consumed_energy_Wh, usage_info = await self._invoke_llm(model, messages, api_key=api_key)
        else:
            answer, total_time, consumed_energy_Wh, usage_info = await self._invoke_llm(model, prompt, api_key=api_key)

        return answer, total_time, consumed_energy_Wh, usage_info


    async def query_rag(self,
                        prompt:str,
                        model:str,
                        reranking: Optional[str],
                        final_prompt: Optional[str],
                        sources: Optional[List[RAGSource]],
                        k: int = 3,
                        specified_document_id: Optional[int]=None,
                        chunking_strategy_id: Optional[int]=None,
                        api_key: Optional[str] = None,
                        **kwargs) -> tuple[LLMResponse, List[RAGSource], float, Optional[float], Optional[dict]]:
        """
        if preprocess_data does not contain the keys final_prompt and sources,
        then this function executes the preprocess.
        Then, it calls the LLM invocation method.
        If specified_document_id exists, then the RAG will operate only on chunks from this
        document.
        If chunking_strategy_id exists, only chunks produced by this chunking
        strategy are retrieved (several strategies can coexist in the same
        Qdrant collection; each point carries its strategy_id in its payload).
        """
        logger.debug("query_rag")
        if not (final_prompt or sources):
            logger.debug("before rag_preprocess")
            final_prompt, sources = await self.rag_preprocess(prompt, reranking, k, specified_document_id,
                                                               chunking_strategy_id=chunking_strategy_id,
                                                               api_key=api_key)
            logger.debug("preprocess done")
        answer, total_time, consumed_energy_Wh, usage_info = await self.query_simple(final_prompt, model, api_key=api_key, **kwargs)
        logger.debug(answer)
        return answer, sources, total_time, consumed_energy_Wh, usage_info


    def _init_llm_clients(self, load_local:bool = False):
        """Initialise les clients Instructor (AtomicAgents) par modèle.

        Les clients sont créés en mode asynchrone et réutilisés entre les
        requêtes ; un agent AtomicAgent frais est construit par appel dans
        _invoke_llm afin de ne pas partager d'historique entre utilisateurs.
        """
        for model_name in MISTRAL_MODELS:
            try:
                self.dict_clients[model_name] = create_client(
                    "mistral", model_name, async_mode=True
                )
                logger.info(f"Modèle Mistral '{model_name}' initialisé avec succès.")
            except Exception as e:
                logger.error(f"Erreur lors de l'initialisation du modèle Mistral '{model_name}': {e}")

        for model_name in GEMINI_MODELS:
            try:
                self.dict_clients[model_name] = create_client(
                    "google", model_name, async_mode=True
                )
                logger.info(f"Modèle Gemini '{model_name}' initialisé avec succès.")
            except Exception as e:
                logger.error(f"Erreur lors de l'initialisation du modèle Gemini '{model_name}': {e}")

        if not load_local:
            return
        for model_name in OLLAMA_MODELS:
            try:
                self.dict_clients[model_name] = create_client(
                    "ollama", model_name, async_mode=True
                )
                logger.info(f"Modèle Ollama '{model_name}' initialisé avec succès.")
            except Exception as e:
                logger.error(f"Erreur lors de l'initialisation du modèle Ollama '{model_name}': {e}")

    def _get_provider_for_model(self, model: str) -> str:
        if model in MISTRAL_MODELS:
            return "mistral"
        if model in GEMINI_MODELS:
            return "google"
        return "ollama"

    def _get_client_for_model(self, model: str, api_key: Optional[str] = None):
        """Retourne le client Instructor pour un modèle.

        Si une clé API personnelle est fournie pour un modèle Mistral, un
        client temporaire est créé avec cette clé au lieu de la clé serveur.
        """
        if api_key and model in MISTRAL_MODELS:
            return create_client("mistral", model, async_mode=True, api_key=api_key)
        if model not in self.dict_clients:
            self.dict_clients[model] = create_client(
                self._get_provider_for_model(model), model, async_mode=True
            )
        return self.dict_clients[model]

    def _get_prompt_embeddings(self, prompt: str, api_key: Optional[str] = None) -> list[float]:
        """
        Transforme le prompt en un vecteur d'embeddings.

        Args:
            prompt (str): Le texte du prompt à transformer.
            api_key (str, optional): Clé API Mistral à utiliser pour l'embedder.
                Si None, l'embedder utilise sa clé par défaut (clé serveur).

        Returns:
            list[float]: Le vecteur d'embeddings du prompt.
        """
        try:
            # Si une clé API est fournie et que l'embedder est un MistralEmbedder,
            # on crée un embedder temporaire avec cette clé.
            embedder = self.embedder
            if api_key and hasattr(embedder, '_api_key'):
                from embedders.api.MistralEmbedder import MistralEmbedder
                embedder = MistralEmbedder(api_key=api_key, model=embedder.model, dimension=embedder.dimension)
            # Utilise le modèle d'embeddings déjà initialisé dans la classe
            # Si embedder est un BaseEmbedder, utiliser embed()
            # Sinon, utiliser embed_query() pour compatibilité avec MistralAIEmbeddings
            if hasattr(embedder, 'embed'):
                embeddings = embedder.embed(prompt)
            else:
                embeddings = embedder.embed_query(prompt)
            return embeddings
        except Exception as e:
            raise ValueError(f"Erreur lors de la transformation du prompt en embeddings : {e}")

    async def _retrieve_top_k_chunks_from_db(self,
                                       prompt_embeddings: List[float],
                                       k: int = 3,
                                       specified_document_id: Optional[int] = None,
                                       chunking_strategy_id: Optional[int] = None) -> List[RAGSource]:
        """
        Recherche les k chunks les plus pertinents dans la base de données Qdrant,
        en utilisant la similarité cosinus entre les embeddings.

        Args:
            prompt_embeddings (List[float]): Embeddings du prompt.
            k (int): Nombre de chunks à retourner.
            specified_document_id (int): Filtre optionnel par document.
            chunking_strategy_id (int): Filtre optionnel par stratégie de chunking
                (champ "strategy_id" du payload des points Qdrant).

        Returns:
            List[RAGSource]: Liste de tuples (chunk, score) triés par pertinence.
        """
        logger.debug(f"retrieve_top_k_chunks_from_db" + f"on document {specified_document_id}" if specified_document_id else "")

        # voir app/indexing/services.py, fonction process_pdf_indexing_job etape 5
        # TODO: est-ce qu'on va utiliser plusieurs collections, ou une seule ?
        # pour l'instant on garde ce modèle de nom
        collection_name = content_collection_name(self.embedder.name, self.embedder.dimension)
        logger.debug(collection_name)
        results = await database.get_top_k_similar_chunks_qdrant(embedding=prompt_embeddings,
                                                                 collection_name=collection_name,
                                                                 k=k,
                                                                 specified_document_id=specified_document_id,
                                                                 chunking_strategy_id=chunking_strategy_id)

        """
        [
        {
            "chunk_id": point.payload.get("chunk_id"),
            "document_id": point.payload.get("document_id"),
            "content": point.payload.get("content"),
            "num_page": point.payload.get("num_page"),
            "position_in_page": point.payload.get("position_in_page"),
            "token_count": point.payload.get("token_count"),
            "metadata": point.payload.get("metadata"),
            "similarity": point.score
        }
        for point in results
    ]
        """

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

    def _build_augmented_prompt(self, initial_prompt: str, sources: List[RAGSource]) -> str:
        chunk_lines = [f"[Document {i}] : {sources[i].content}" for i in range(len(sources))]
        context_string = "\n".join(chunk_lines)
        return self.RAG_template.format(question=initial_prompt, context=context_string)

    def rerank(self,
            sources: List[RAGSource],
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

    async def rag_preprocess(self,
                             prompt: str,
                             reranking: Optional[str],
                             k: int = 3,
                             specified_document_id: Optional[int] = None,
                             chunking_strategy_id: Optional[int] = None,
                             api_key: Optional[str] = None) -> tuple[str, List[RAGSource]]:
        """
        Établit les étapes préliminaires du RAG :
        1. Transforme le prompt en embeddings.
        2. Recherche les k chunks les plus pertinents.

        Args:
            prompt (str): Le texte du prompt.
            k (int): Nombre de chunks à retourner.
            reranking (str): optional operation to rerank the documents retrieved with another algorithm
            specified_document_id (str): if specified, will compute only the given document
            chunking_strategy_id (int): if specified, only chunks produced by this
                chunking strategy are retrieved (allows comparing strategies).
        Returns:
            list: Liste des k chunks les plus pertinents (avec leurs scores et métadonnées).
        """
        logger.debug("rag_preprocess")

        try:
            # 1. Transforme le prompt en embeddings
            prompt_embeddings = self._get_prompt_embeddings(prompt, api_key=api_key)
            # 2. Recherche les 3*k chunks les plus pertinents
            top_k_chunks = await self._retrieve_top_k_chunks_from_db(prompt_embeddings,
                                                                     self.rag_rerank_ndocs_coeff*k,
                                                                     specified_document_id,
                                                                     chunking_strategy_id=chunking_strategy_id)
            # 3. Reranking pour garder k chunks
            logger.debug("reranking: {}".format(reranking))
            if reranking:
                self.rerank(top_k_chunks, prompt, k, method=reranking)
            logger.debug("reranking done")
            augmented_prompt = self._build_augmented_prompt(prompt, top_k_chunks[:k])
            return augmented_prompt, top_k_chunks[:k]
        except Exception as e:
            raise ValueError(f"Erreur lors du prétraitement RAG : {e}")

    async def rag_preprocess_multi_strategies(self,
                                              prompt: str,
                                              chunking_strategy_ids: List[int],
                                              reranking: Optional[str] = None,
                                              k: int = 3,
                                              specified_document_id: Optional[int] = None,
                                              api_key: Optional[str] = None) -> Dict[int, tuple[str, List[RAGSource]]]:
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

        Returns:
            Dict[int, tuple[str, List[RAGSource]]]: pour chaque strategy_id,
            le (prompt augmenté, sources) obtenu avec cette stratégie.
        """
        import asyncio
        prompt_embeddings = self._get_prompt_embeddings(prompt, api_key=api_key)

        async def _one_strategy(strategy_id: int) -> tuple[int, tuple[str, List[RAGSource]]]:
            top_k_chunks = await self._retrieve_top_k_chunks_from_db(
                prompt_embeddings,
                self.rag_rerank_ndocs_coeff * k,
                specified_document_id,
                chunking_strategy_id=strategy_id,
            )
            if reranking:
                self.rerank(top_k_chunks, prompt, k, method=reranking)
            augmented_prompt = self._build_augmented_prompt(prompt, top_k_chunks[:k])
            return strategy_id, (augmented_prompt, top_k_chunks[:k])

        results = await asyncio.gather(*[_one_strategy(sid) for sid in chunking_strategy_ids])
        return dict(results)

    async def query_rag_compare_strategies(self,
                                           prompt: str,
                                           model: str,
                                           chunking_strategy_ids: List[int],
                                           reranking: Optional[str] = None,
                                           k: int = 3,
                                           specified_document_id: Optional[int] = None,
                                           api_key: Optional[str] = None,
                                           **kwargs) -> List[dict]:
        """
        Compare plusieurs stratégies de chunking sur la même question :
        pour chaque stratégie, récupère les chunks de cette stratégie uniquement,
        construit le prompt augmenté, puis génère une réponse avec le modèle.

        Args:
            prompt (str): La question de l'utilisateur.
            model (str): Le modèle LLM à utiliser (identique pour toutes les stratégies).
            chunking_strategy_ids (List[int]): Stratégies de chunking à comparer.
            reranking (str): méthode de reranking optionnelle.
            k (int): Nombre de chunks par stratégie.
            specified_document_id (int): filtre optionnel par document.
            api_key (str): clé API optionnelle.

        Returns:
            List[dict]: une entrée par stratégie, avec les clés
            strategy_id, answer, sources, total_time, consumed_energy_Wh, usage_info.
        """
        import asyncio
        preprocessed = await self.rag_preprocess_multi_strategies(
            prompt, chunking_strategy_ids, reranking, k, specified_document_id, api_key=api_key
        )

        async def _one_strategy(strategy_id: int) -> dict:
            final_prompt, sources = preprocessed[strategy_id]
            answer, total_time, consumed_energy_Wh, usage_info = await self.query_simple(
                final_prompt, model, api_key=api_key, **kwargs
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


    async def _invoke_llm(self, model: str, prompt: Union[str, list], api_key: Optional[str] = None) -> tuple[LLMResponse, float, float, Optional[dict]]:
        """
        Encapsule l'appel à l'agent AtomicAgents, en ajoutant le temps d'execution.
        Accepte soit un prompt string, soit une liste de messages (pour l'historique).
        Si `api_key` est fourni, un client LLM temporaire est créé avec cette clé
        (clé personnelle de l'utilisateur) au lieu de la clé interne du serveur.
        Extrait également la consommation réelle (tokens d'entrée, en cache, de sortie)
        fournie par le fournisseur, et calcule le coût estimé de la requête en euros
        à partir de la grille tarifaire de config/models/models.csv.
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

        client = self._get_client_for_model(model, api_key=api_key)
        # Un agent et un historique vierges par appel : pas de fuite de
        # conversation entre requêtes/utilisateurs.
        agent = get_chat_agent(
            model,
            provider=self._get_provider_for_model(model),
            client=client,
            history=ChatHistory(),
        )
        try:
            if isinstance(prompt, list):
                response = await self._run_with_history(agent, prompt)
            else:
                response = await agent.run_async(
                    BasicChatInputSchema(chat_message=prompt)
                )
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
        usage_info = self._extract_usage_and_cost(model, raw_completion)
        answer = LLMResponse(
            content=response.chat_message,
            usage_metadata=self._build_usage_metadata(usage_info),
        )
        return answer, elapsed_time, consumed_energy, usage_info

    async def _run_with_history(self, agent, messages: list):
        """Exécute l'agent avec une liste de messages {"role", "content"}.

        Tous les messages sauf le dernier sont chargés dans l'historique de
        l'agent ; le dernier est passé comme entrée utilisateur de run_async.
        """
        history = agent.history
        for message in messages[:-1]:
            role = message.get("role", "user")
            content = message.get("content", "")
            if role == "assistant":
                history.add_message(role, BasicChatOutputSchema(chat_message=content))
            else:
                history.add_message(role, BasicChatInputSchema(chat_message=content))
        last = messages[-1]
        return await agent.run_async(
            BasicChatInputSchema(chat_message=last.get("content", ""))
        )

    @staticmethod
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

    def _extract_usage_and_cost(self, model: str, raw_completion) -> Optional[dict]:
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
