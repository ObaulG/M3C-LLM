# agents/rag_agent.py
"""Factories d'agents AtomicAgents pour les appels LLM du pipeline RAG.

- `get_rag_agent` : agent RAG dont le prompt système (instructions de réponse
  à partir d'extraits de documents) est chargé depuis agents/prompts/llm.yaml.
- `get_llm_agent` : agent LLM classique (chat libre) avec son propre prompt,
  chargé depuis le même fichier.

Comme les autres agents de l'application, chaque factory crée un AtomicAgent
dans lequel on charge le prompt et les éventuels paramètres (température...).
"""
from typing import Optional, Union

import instructor
from instructor import Instructor, AsyncInstructor
from atomic_agents import (
    AtomicAgent,
    AgentConfig,
    BaseIOSchema,
    BasicChatInputSchema,
    BasicChatOutputSchema,
)
from atomic_agents.context import SystemPromptGenerator, ChatHistory
from pydantic import Field

from .instructor_factory import create_client
from .prompt_loader import get_prompt


class RAGRequestInput(BaseIOSchema):
    """Entrée de l'agent RAG : question de l'utilisateur et extraits de documents."""

    question: str = Field(
        ...,
        description="La question à laquelle l'agent doit répondre."
    )
    context: str = Field(
        ...,
        description=(
            "Les extraits de documents numérotés ([Document 0], [Document 1], ...) "
            "à utiliser uniquement pour répondre à la question."
        )
    )


# Fallbacks utilises si le prompt YAML n'est pas disponible
_FALLBACK_RAG_PROMPT = SystemPromptGenerator(
    background=[
        "Votre tâche est de répondre aux questions de manière précise, claire et détaillée en vous basant sur les informations fournies dans les extraits de documents transmis dans le message utilisateur.",
    ],
    steps=[
        "Lire attentivement les extraits de documents numérotés ([Document 0], [Document 1], ...) fournis dans le message utilisateur.",
        "Identifier les informations pertinentes pour répondre à la question posée.",
        "Rédiger une réponse concise et structurée en citant les sources utilisées.",
    ],
    output_instructions=[
        "Utilisez uniquement les informations fournies dans les extraits de documents pour répondre à la question.",
        "Si la réponse ne peut pas être déduite des extraits, répondez : \"Je n'ai pas assez d'informations pour répondre à cette question.\"",
        "Répondez de manière concise et structurée.",
        "Citez les sources des informations utilisées en mentionnant les identifiants des extraits (par exemple, \"Source : [Document 1, Page 2]\").",
        "Répondez en français.",
    ],
)

_FALLBACK_LLM_PROMPT = SystemPromptGenerator(
    background=[
        "This is a conversation with a helpful and friendly AI assistant.",
        "The assistant answers in French unless the user asks otherwise.",
    ],
    steps=[],
    output_instructions=[
        "Answer concisely and structure the response in markdown when relevant.",
    ],
)


def get_rag_agent(model: str,
                  provider: str = "mistral",
                  api_key: Optional[str] = None,
                  async_mode: bool = True,
                  temperature: float = 0.7,
                  instructor_mode: instructor.Mode = instructor.Mode.JSON,
                  history: Optional[ChatHistory] = None,
                  client: Optional[Union[Instructor, AsyncInstructor]] = None
                  ) -> AtomicAgent[RAGRequestInput, BasicChatOutputSchema]:
    """
    Crée un agent RAG (réponse à une question à partir d'extraits de documents).

    Args:
        model: Identifiant du modèle (ex. "mistral-small-2603").
        provider: Fournisseur ("mistral", "ollama" ou "google").
        api_key: Clé API optionnelle (clé personnelle de l'utilisateur).
        async_mode: Si True, le client est asynchrone (utiliser run_async).
        temperature: Température de génération.
        instructor_mode: Mode Instructor pour la sortie structurée.
        history: Historique de conversation optionnel (vierge par défaut).
        client: Client Instructor déjà construit. Si None, il est créé via
            create_client (avec api_key).

    Returns:
        Un AtomicAgent[RAGRequestInput, BasicChatOutputSchema] dont le prompt
        système est chargé depuis agents/prompts/llm.yaml (entrée "rag").
    """
    if client is None:
        client = create_client(
            provider,
            model,
            async_mode=async_mode,
            instructor_mode=instructor_mode,
            api_key=api_key,
        )
    system_prompt = get_prompt("llm", "rag") or _FALLBACK_RAG_PROMPT
    return AtomicAgent[RAGRequestInput, BasicChatOutputSchema](
        config=AgentConfig(
            client=client,
            model=model,
            history=history or ChatHistory(),
            system_prompt_generator=system_prompt,
            model_api_parameters={"temperature": temperature},
        )
    )


def get_llm_agent(model: str,
                  provider: str = "mistral",
                  api_key: Optional[str] = None,
                  async_mode: bool = True,
                  temperature: float = 0.7,
                  instructor_mode: instructor.Mode = instructor.Mode.JSON,
                  history: Optional[ChatHistory] = None,
                  client: Optional[Union[Instructor, AsyncInstructor]] = None
                  ) -> AtomicAgent[BasicChatInputSchema, BasicChatOutputSchema]:
    """
    Crée un agent LLM classique (chat libre, sans retrieval de documents).

    Mêmes paramètres que get_rag_agent. Le prompt système est chargé depuis
    agents/prompts/llm.yaml (entrée "default").
    """
    if client is None:
        client = create_client(
            provider,
            model,
            async_mode=async_mode,
            instructor_mode=instructor_mode,
            api_key=api_key,
        )
    system_prompt = get_prompt("llm", "default") or _FALLBACK_LLM_PROMPT
    return AtomicAgent[BasicChatInputSchema, BasicChatOutputSchema](
        config=AgentConfig(
            client=client,
            model=model,
            history=history or ChatHistory(),
            system_prompt_generator=system_prompt,
            model_api_parameters={"temperature": temperature},
        )
    )
