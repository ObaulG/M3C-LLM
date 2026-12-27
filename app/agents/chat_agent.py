# agents/chat_agent.py
from typing import Optional, Union

import instructor
from instructor import Instructor, AsyncInstructor
from atomic_agents import (
    AtomicAgent,
    AgentConfig,
    BasicChatInputSchema,
    BasicChatOutputSchema,
)
from atomic_agents.context import SystemPromptGenerator, ChatHistory

from .instructor_factory import create_client

# Prompt système minimal : les instructions métier (ex. template RAG) sont
# portées par le message utilisateur, comme dans l'ancien pipeline LangChain.
_DEFAULT_SYSTEM_PROMPT = SystemPromptGenerator(
    background=[
        "This is a conversation with a helpful and friendly AI assistant.",
        "The assistant answers in French unless the user asks otherwise.",
    ],
    steps=[],
    output_instructions=[
        "Answer concisely and structure the response in markdown when relevant.",
    ],
)


def get_chat_agent(model: str,
                   provider: str = "mistral",
                   api_key: Optional[str] = None,
                   async_mode: bool = True,
                   temperature: float = 0.7,
                   instructor_mode: instructor.Mode = instructor.Mode.JSON,
                   system_prompt_generator: Optional[SystemPromptGenerator] = None,
                   history: Optional[ChatHistory] = None,
                   client: Optional[Union[Instructor, AsyncInstructor]] = None
                   ) -> AtomicAgent[BasicChatInputSchema, BasicChatOutputSchema]:
    """
    Crée un agent de chat générique (texte libre) basé sur AtomicAgents.

    Args:
        model: Identifiant du modèle (ex. "mistral-small-2603").
        provider: Fournisseur ("mistral", "ollama" ou "google").
        api_key: Clé API optionnelle (clé personnelle de l'utilisateur).
            Si None, la clé par défaut du serveur est utilisée.
        async_mode: Si True, le client est asynchrone (utiliser run_async).
        temperature: Température de génération.
        instructor_mode: Mode Instructor pour la sortie structurée.
        system_prompt_generator: Prompt système optionnel. Si None, un prompt
            générique minimal est utilisé.
        history: Historique de conversation optionnel. Si None, un historique
            vierge est créé (recommandé pour éviter les fuites entre requêtes).
        client: Client Instructor déjà construit. Si None, il est créé via
            create_client (avec api_key).

    Returns:
        Un AtomicAgent dont l'entrée et la sortie sont des schemas de chat
        à champ unique (chat_message).
    """
    if client is None:
        client = create_client(
            provider,
            model,
            async_mode=async_mode,
            instructor_mode=instructor_mode,
            api_key=api_key,
        )
    return AtomicAgent[BasicChatInputSchema, BasicChatOutputSchema](
        config=AgentConfig(
            client=client,
            model=model,
            history=history or ChatHistory(),
            system_prompt_generator=system_prompt_generator or _DEFAULT_SYSTEM_PROMPT,
            model_api_parameters={"temperature": temperature},
        )
    )
