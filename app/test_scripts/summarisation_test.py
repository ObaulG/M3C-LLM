from summariser import Summariser
from helper import M3C_BASE_URL

DOCUMENT_ID = "dbd5f14a9e6545880b0cd505583ea7d1fe1e8b3d.pdf"
PDF_URL = f"{M3C_BASE_URL}{DOCUMENT_ID}"
# --- Schémas et agents (inchangés) ---
# (Utilisez les définitions de SummarizeRequestInput, SummaryResult, RecommendationRequestInput, RecommendationResult, et les agents get_summary_agent et get_recommendation_agent de la réponse précédente)


def main():
    summariser = Summariser("mistral-large-latest")
    summary = summariser.summarise(DOCUMENT_ID, PDF_URL)
    print(summary)

if __name__ == "__main__":
    main()
