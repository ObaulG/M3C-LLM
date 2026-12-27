"""Utilitaire pour charger conditionnellement torch et monitorer la RAM.

La variable d'environnement ``LOAD_TORCH`` contrôle le chargement de torch
(et des librairies associées comme sentence-transformers) :

- ``LOAD_TORCH=false`` (défaut) : torch n'est jamais importé. À utiliser
  quand les LLM tournent sur une machine distante ou via une API externe.
- ``LOAD_TORCH=true`` : torch est importé à la demande et la consommation
  RAM est loggée. À utiliser quand les LLM tournent sur le même appareil
  que le script (ex. Ollama local).
"""

import logging
import os

logger = logging.getLogger(__name__)

_torch_module = None


def is_load_torch_enabled() -> bool:
    """Retourne True si LOAD_TORCH est défini à true/1/yes."""
    return os.getenv("LOAD_TORCH", "false").lower() in ("true", "1", "yes")


def get_torch():
    """Importe torch paresseusement si LOAD_TORCH est activé.

    Returns:
        Le module torch, ou None si LOAD_TORCH est désactivé.
    """
    global _torch_module
    if not is_load_torch_enabled():
        return None
    if _torch_module is None:
        import torch
        _torch_module = torch
        log_memory_usage("après import torch")
    return _torch_module


def log_memory_usage(tag: str = "") -> None:
    """Logge la consommation RAM du processus courant (RSS en Mo).

    Nécessite psutil. Si psutil n'est pas installé, un avertissement est
    loggé une seule fois et la fonction ne fait rien.
    """
    try:
        import psutil
    except ImportError:
        logger.warning("psutil non installé, impossible de monitorer la RAM (pip install psutil)")
        return
    rss = psutil.Process(os.getpid()).memory_info().rss / 1024 / 1024
    label = f" [{tag}]" if tag else ""
    logger.info("RAM%s : %.0f Mo (RSS)", label, rss)
