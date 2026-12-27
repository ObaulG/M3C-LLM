import io
import logging
import os

import pdfplumber
from langchain_text_splitters import NLTKTextSplitter
from urllib.request import urlopen

logger = logging.getLogger(__name__)

# sentence-transformers (et torch sous-jacent) n'est chargé que si LOAD_TORCH=true,
# c'est-à-dire quand les LLM tournent sur le même appareil que le script.
_model = None


def _get_model():
    global _model
    if _model is None:
        if os.getenv("LOAD_TORCH", "false").lower() not in ("true", "1", "yes"):
            raise RuntimeError(
                "calculate_cosine_similarity nécessite LOAD_TORCH=true "
                "(charge sentence-transformers/torch en mémoire)."
            )
        from sentence_transformers import SentenceTransformer
        _model = SentenceTransformer('paraphrase-multilingual-MiniLM-L12-v2')  # Modèle multilingue
        try:
            from app.torch_monitor import log_memory_usage
        except ImportError:
            from torch_monitor import log_memory_usage
        log_memory_usage("après chargement SentenceTransformer")
    return _model


def calculate_cosine_similarity(text1: str, text2: str) -> float:
    """
    Calcule la similarité cosinus entre deux textes.
    """
    from sklearn.metrics.pairwise import cosine_similarity
    model = _get_model()
    embeddings = model.encode([text1, text2])
    similarity = cosine_similarity([embeddings[0]], [embeddings[1]])[0][0]
    return round(similarity, 2)  # Arrondi à 2 décimales

M3C_BASE_URL = "https://m3c.universita.corsica/files/original/"

def extract_text_from_pdf(pdf_path: str) -> str:
    """Extraire le texte d'un fichier PDF."""
    text = ""
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            text += page.extract_text() + "\n"
    return text

def extract_text_from_pdf_url(pdf_url: str) -> str:
    """Extraire le texte d'un fichier PDF accessible via une URL."""
    with urlopen(pdf_url) as response:
        pdf_bytes = response.read()
    text = ""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text += page.extract_text() + "\n"
    return text

def split_text_in_chunks(text: str, chunk_size: int, chunk_overlap: int = 50) -> list:
    splitter = NLTKTextSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    chunks = splitter.split_text(text)
    return chunks
