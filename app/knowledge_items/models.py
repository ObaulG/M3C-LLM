"""Modèles Pydantic pour la génération de knowledge_items à partir de chunks.

Conforme au schéma défini dans app/database/user_knowledge_model.sql
(section 2 : knowledge_items, knowledge_item_entities, knowledge_item_themes,
knowledge_sources, et tables de référence entities / themes).
"""
from typing import Optional, List, Dict, Any
from datetime import datetime
from pydantic import BaseModel, Field


class EntityCandidateModel(BaseModel):
    """Candidat d'entité associé à une connaissance extraite."""
    name: str = Field(..., description="Nom complet de l'entité")
    type: str = Field(
        default="other",
        description="Type d'entité: person, place, work, event, practice, other"
    )
    confidence: float = Field(default=1.0, ge=0.0, le=1.0, description="Confiance 0-1")


class ThemeCandidateModel(BaseModel):
    """Candidat de thème associé à une connaissance extraite."""
    name: str = Field(..., description="Nom du thème")
    confidence: float = Field(default=1.0, ge=0.0, le=1.0, description="Confiance 0-1")


class SourceReferenceModel(BaseModel):
    """Référence vers la source d'une connaissance (chunk/document)."""
    document_id: Optional[str] = Field(default=None, description="Identifiant du document")
    chunk_id: Optional[str] = Field(default=None, description="Identifiant du chunk")
    excerpt: str = Field(default="", description="Extrait exact de la source")
    page: Optional[int] = Field(default=None, description="Numéro de page")
    position_in_page: Optional[int] = Field(default=None, description="Position dans la page")
    position_start: int = Field(default=0, description="Position de début (0-based)")
    position_end: int = Field(default=0, description="Position de fin (0-based)")
    uri: Optional[str] = Field(default=None, description="URI spécifique de la source")


class KnowledgeItemModel(BaseModel):
    """Un knowledge_item candidat extrait par le LLM.

    Les champs correspondent à la table knowledge_items et à ses relations
    (entities, themes, sources) définies dans user_knowledge_model.sql.
    """
    proposition: str = Field(..., description="Proposition ou information formulée et vérifiable")
    summary: Optional[str] = Field(default=None, description="Résumé ou titre court")
    entities: List[EntityCandidateModel] = Field(
        default_factory=list, description="Entités associées (knowledge_item_entities)"
    )
    themes: List[ThemeCandidateModel] = Field(
        default_factory=list, description="Thèmes associés (knowledge_item_themes)"
    )
    source_reference: SourceReferenceModel = Field(
        default_factory=SourceReferenceModel,
        description="Référence à la source (knowledge_sources)"
    )
    confidence: float = Field(default=1.0, ge=0.0, le=1.0, description="Confiance 0-1")
    is_verified: bool = Field(default=False, description="La connaissance a-t-elle été vérifiée")
    verification_notes: Optional[str] = Field(default=None, description="Notes de vérification")


class QAItemRequestModel(BaseModel):
    """Une paire question/réponses fournie pour la génération de knowledge_items
    à partir des questions (mode comparaison avec l'extraction depuis le chunk)."""
    question_id: Optional[int] = Field(default=None, description="ID de la question")
    question: str = Field(..., description="Contenu de la question")
    answers: List[str] = Field(
        default_factory=list,
        description="Contenu des réponses associées à la question",
    )


class KnowledgeGenerationRequest(BaseModel):
    """Requête pour générer des knowledge_items à partir d'un chunk."""
    chunk_id: str = Field(..., description="ID du chunk (text_chunks.id) à analyser")
    document_id: Optional[int] = Field(
        default=None,
        description="ID du document (text_documents.id) auquel appartient le chunk"
    )
    model: str = Field(
        default="mistral-large-4",
        description="Modèle LLM à utiliser pour l'extraction"
    )


class KnowledgeGenerationForDocumentRequest(BaseModel):
    """Requête pour générer des knowledge_items sur l'ensemble des chunks d'un document."""
    document_id: int = Field(
        ...,
        description="ID du document (text_documents.id) dont tous les chunks seront analysés",
    )
    model: str = Field(
        default="mistral-large-4",
        description="Modèle LLM à utiliser pour l'extraction",
    )
    source: str = Field(
        default="chunks",
        description="Source de la génération : 'chunks' (texte des chunks) ou "
                    "'questions' (questions/réponses disponibles pour chaque chunk)",
    )
    chunking_strategy_id: Optional[int] = Field(
        default=None,
        description="ID de la stratégie de chunking (text_chunking_strategies.id) : seuls les chunks "
                    "découpés avec cette stratégie sont analysés. Si None, tous les chunks du document "
                    "sont analysés, quelles que soient leurs stratégies (permet aussi de comparer "
                    "les stratégies en lançant un job par stratégie).",
    )


class ChunkGenerationStatusModel(BaseModel):
    """Statut de la génération pour un chunk d'un document."""
    chunk_id: str = Field(..., description="ID du chunk analysé")
    status: str = Field(..., description="Statut: success, empty, error")
    count: int = Field(default=0, description="Nombre de knowledge_items extraits du chunk")
    error: Optional[str] = Field(default=None, description="Message d'erreur éventuel")


class KnowledgeGenerationForDocumentResponse(BaseModel):
    """Réponse contenant les knowledge_items générés pour l'ensemble des chunks d'un document."""
    document_id: int = Field(..., description="ID du document analysé")
    model: str = Field(..., description="Modèle LLM utilisé")
    knowledge_items: List[KnowledgeItemModel] = Field(
        default_factory=list, description="knowledge_items extraits (tous chunks confondus)"
    )
    count: int = Field(default=0, description="Nombre total de knowledge_items extraits")
    chunks_total: int = Field(default=0, description="Nombre de chunks du document")
    chunks_processed: int = Field(default=0, description="Nombre de chunks traités avec succès")
    chunks_failed: int = Field(default=0, description="Nombre de chunks en erreur")
    chunk_statuses: List[ChunkGenerationStatusModel] = Field(
        default_factory=list, description="Statut de génération par chunk"
    )
    generation_time: float = Field(..., description="Temps de génération en secondes")


class KnowledgeGenerationJobModel(BaseModel):
    """Modèle pour un job de génération de knowledge_items sur l'ensemble
    des chunks d'un document."""
    job_id: str = Field(..., description="ID unique du job")
    job_type: str = Field(default="ki-generation", description="Type de job")
    status: str = Field(
        ...,
        description="Statut du job: pending, running, completed, completed_with_errors, failed",
    )
    created_at: str = Field(..., description="Date de création (ISO format)")
    updated_at: str = Field(..., description="Date de dernière mise à jour (ISO format)")
    document_categories: List[str] = Field(
        default_factory=list, description="Catégories de documents concernées"
    )
    total_documents: int = Field(
        default=0, description="Nombre total de chunks à traiter"
    )
    processed_documents: int = Field(
        default=0, description="Nombre de chunks déjà traités"
    )
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description="Paramètres du job (document_id, model_name, source)",
    )
    progress: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="Progression détaillée par chunk (chunk_id -> statut, items générés)",
    )
    errors: List[str] = Field(
        default_factory=list, description="Liste des erreurs rencontrées"
    )
    error_message: Optional[str] = Field(
        default=None, description="Message d'erreur global si le job a échoué"
    )


class KnowledgeGenerationJobListResponse(BaseModel):
    """Réponse pour la liste des jobs de génération de knowledge_items."""
    jobs: List[KnowledgeGenerationJobModel] = Field(
        default_factory=list, description="Liste de tous les jobs"
    )
    count: int = Field(default=0, description="Nombre total de jobs")


class KnowledgeGenerationJobCreateResponse(BaseModel):
    """Réponse pour la création d'un job de génération de knowledge_items."""
    job_id: str = Field(..., description="ID du job créé")
    message: str = Field(
        default="Job de génération de knowledge_items créé avec succès",
        description="Message de confirmation",
    )
    job: KnowledgeGenerationJobModel = Field(
        ..., description="Détails du job créé"
    )


class KnowledgeGenerationFromQuestionsRequest(BaseModel):
    """Requête pour générer des knowledge_items à partir des questions/réponses
    associées à un chunk (mode comparaison avec l'extraction depuis le chunk)."""
    chunk_id: Optional[str] = Field(
        default=None,
        description="ID du chunk (text_chunks.id) auquel sont rattachées les questions",
    )
    document_id: Optional[int] = Field(
        default=None,
        description="ID du document (text_documents.id) auquel appartient le chunk"
    )
    question_id: Optional[int] = Field(
        default=None,
        description="ID de la question (text_questions.question_id) si la génération "
                    "porte sur une seule question. Doit correspondre au qa_item fourni.",
    )
    qa_items: List[QAItemRequestModel] = Field(
        ...,
        description="Paires question/réponses à analyser (une seule si question_id est fourni)",
    )
    model: str = Field(
        default="mistral-large-4",
        description="Modèle LLM à utiliser pour l'extraction",
    )


class KnowledgeGenerationResponse(BaseModel):
    """Réponse contenant les knowledge_items générés pour un chunk."""
    chunk_id: str = Field(..., description="ID du chunk analysé")
    document_id: Optional[int] = Field(default=None, description="ID du document")
    model: str = Field(..., description="Modèle LLM utilisé")
    question_id: Optional[int] = Field(
        default=None,
        description="ID de la question si la génération porte sur une seule question",
    )
    knowledge_items: List[KnowledgeItemModel] = Field(
        default_factory=list, description="knowledge_items extraits"
    )
    count: int = Field(default=0, description="Nombre de knowledge_items extraits")
    generation_time: float = Field(..., description="Temps de génération en secondes")


class KnowledgeSaveRequest(BaseModel):
    """Requête pour sauvegarder des knowledge_items en base (table knowledge_items et relations)."""
    knowledge_items: List[KnowledgeItemModel] = Field(
        ..., description="knowledge_items à sauvegarder"
    )
    chunk_id: Optional[str] = Field(
        default=None,
        description="ID du chunk source (text_chunks.id), utilisé pour knowledge_sources"
    )
    document_id: Optional[int] = Field(
        default=None,
        description="ID du document source (text_documents.id)"
    )
    question_id: Optional[int] = Field(
        default=None,
        description="ID de la question (text_questions.question_id) à laquelle relier "
                    "chaque knowledge_item sauvegardé (table knowledge_item_questions)",
    )


class KnowledgeSaveResult(BaseModel):
    """Résultat de la sauvegarde d'un knowledge_item."""
    knowledge_id: int = Field(..., description="ID du knowledge_items créé/récupéré")
    proposition: str = Field(..., description="Proposition sauvegardée")
    entities_count: int = Field(default=0, description="Nombre d'entités liées")
    themes_count: int = Field(default=0, description="Nombre de thèmes liés")
    source_saved: bool = Field(default=False, description="Une source a-t-elle été enregistrée")


class KnowledgeSaveResponse(BaseModel):
    """Réponse de la sauvegarde de knowledge_items."""
    success: bool = Field(..., description="Succès de l'opération")
    saved_ids: List[int] = Field(
        default_factory=list, description="IDs des knowledge_items sauvegardés"
    )
    results: List[KnowledgeSaveResult] = Field(
        default_factory=list, description="Détail par knowledge_item"
    )
    count: int = Field(default=0, description="Nombre de knowledge_items sauvegardés")
    message: str = Field(default="", description="Message de confirmation")
