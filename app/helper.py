import io

import pdfplumber
from langchain_text_splitters import NLTKTextSplitter
from urllib.request import urlopen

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
