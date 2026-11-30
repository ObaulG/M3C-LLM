"""
Helpers partagés pour la gestion multi-stratégies de découpage en chunks.

Une stratégie de chunking est une ligne de la table `text_chunking_strategies`
(id, name, method, chunk_size, char_size, overlap). Plusieurs stratégies peuvent
coexister : les chunks (MySQL `text_chunks`) portent un `strategy_id`, et les
points Qdrant (collections "LD-<embedder>-<dim>") portent un `strategy_id`
dans leur payload, ce qui permet de filtrer la récupération par stratégie.

Ce module ne dépend ni de MySQL ni de Qdrant au niveau des imports (le client
Qdrant n'est importé que dans la fonction qui construit le filtre), afin de
pouvoir être testé unitairement sans base de données.
"""

from typing import Any, Dict, List, Optional, Sequence

# Méthode de découpage par défaut utilisée par le job d'indexation PDF
# (RecursiveCharacterTextSplitter, en caractères).
CHARACTER_METHOD = "character"

# Préfixe utilisé dans le nom canonique d'une stratégie de type "character",
# pour rester compatible avec les stratégies existantes
# (ex: "recursive_char_2700_overlap_400").
_CHARACTER_NAME_PREFIX = "recursive_char"

# Préfixe des collections Qdrant contenant les embeddings du contenu des documents.
CONTENT_COLLECTION_PREFIX = "LD"


def build_strategy_name(chunk_size: int, overlap: int, method: str = CHARACTER_METHOD) -> str:
    """
    Construit le nom canonique d'une stratégie de chunking.

    Pour la méthode "character", le nom est de la forme
    "recursive_char_<chunk_size>_overlap_<overlap>" (format historique,
    ex: "recursive_char_2700_overlap_400"). Pour les autres méthodes,
    "<method>_<chunk_size>_overlap_<overlap>".
    """
    prefix = _CHARACTER_NAME_PREFIX if method == CHARACTER_METHOD else method
    return f"{prefix}_{chunk_size}_overlap_{overlap}"


def content_collection_name(embedder_name: str, dimension: int) -> str:
    """Nom de la collection Qdrant des embeddings de contenu pour un embedder."""
    return f"{CONTENT_COLLECTION_PREFIX}-{embedder_name}-{dimension}"


def strategy_label(strategy: Optional[Dict[str, Any]]) -> str:
    """
    Label lisible d'une stratégie, ex:
    "recursive_char_2700_overlap_400 (character, chunk_size=2700, overlap=400)".
    Retourne "stratégie inconnue" si la stratégie est None.
    """
    if not strategy:
        return "stratégie inconnue"
    name = strategy.get("name") or f"strategy_{strategy.get('id')}"
    parts = [str(name)]
    method = strategy.get("method")
    if method:
        parts.append(str(method))
    details = []
    if strategy.get("chunk_size") is not None:
        details.append(f"chunk_size={strategy['chunk_size']}")
    if strategy.get("overlap") is not None:
        details.append(f"overlap={strategy['overlap']}")
    if details:
        parts.append(", ".join(details))
    if len(parts) == 1:
        return name
    return f"{name} ({', '.join(parts[1:])})"


def resolve_strategy_ids(
    chunking_strategy_id: Optional[int] = None,
    chunking_strategy_ids: Optional[Sequence[int]] = None,
) -> Optional[List[int]]:
    """
    Normalise la sélection de stratégies fournie par l'utilisateur :
    - soit un id unique (chunking_strategy_id),
    - soit une liste d'ids (chunking_strategy_ids, pour comparer plusieurs stratégies).

    Returns:
        Liste d'ids dédupliquée (ordre conservé), ou None si aucune sélection.

    Raises:
        ValueError: si les deux paramètres sont fournis en même temps.
    """
    if chunking_strategy_id is not None and chunking_strategy_ids:
        raise ValueError(
            "Fournir soit 'chunking_strategy_id', soit 'chunking_strategy_ids', pas les deux."
        )
    if chunking_strategy_ids:
        ids = list(dict.fromkeys(int(i) for i in chunking_strategy_ids))
        return ids or None
    if chunking_strategy_id is not None:
        return [int(chunking_strategy_id)]
    return None


def build_strategy_filter_qdrant(strategy_ids: Optional[Sequence[int]]):
    """
    Construit un filtre Qdrant sur le champ payload "strategy_id".

    Args:
        strategy_ids: liste d'ids de stratégies ; None ou vide -> aucun filtre.

    Returns:
        Un models.Filter Qdrant (must: FieldCondition sur "strategy_id"),
        ou None si aucune stratégie n'est demandée.
    """
    if not strategy_ids:
        return None
    from qdrant_client import models

    ids = [int(i) for i in strategy_ids]
    if len(ids) == 1:
        match = models.MatchValue(value=ids[0])
    else:
        match = models.MatchAny(any=ids)
    return models.Filter(
        must=[
            models.FieldCondition(
                key="strategy_id",
                match=match,
            )
        ]
    )
