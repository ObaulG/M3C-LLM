"""
Services pour la récupération des données du profil utilisateur.

Ce module contient toutes les fonctions pour récupérer et agréger les données
nécessaires à l'affichage de la page de profil.
"""
import json
from typing import Optional, List, Dict, Any, Tuple
from datetime import datetime
import aiomysql

from knowledge.interpretability import (
    DISPLAY_STATE_LABELS,
    build_explanation,
    compute_status,
    derive_display_state,
    evidence_detail,
)

from .models import (
    UserProfile,
    ProfileStats,
    VisitedResource,
    ThemeStats,
    KnowledgeItem,
    EntityInfo,
    SourceInfo,
    ThemeKnowledgeGroup,
    UserProfileResponse,
    KnowledgeStatus,
    ObservationRecord,
    ObservationTargetInfo,
    ObservationTypeStats,
    ObservationType,
)


# ============================================================================
# Fonctions de base pour la connexion à la base de données
# ============================================================================

async def _get_profile_db_connection():
    """Retourne une connexion à la base de données pour le module profile."""
    from database.database import get_db_connection as base_get_db_connection
    return await base_get_db_connection()


# ============================================================================
# Fonctions pour récupérer le profil utilisateur
# ============================================================================

async def get_user_profile(user_id: str, conn) -> Optional[UserProfile]:
    """
    Récupère les informations de base du profil utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        
    Returns:
        UserProfile ou None si l'utilisateur n'existe pas
    """
    query = """
        SELECT 
            user_id,
            languages,
            visit_goal,
            detail_level,
            accessibility_needs,
            is_active,
            profile_visible,
            last_activity_at,
            created_at
        FROM user_profiles 
        WHERE user_id = %s
    """
    
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id,))
        result = await cursor.fetchone()
        
    if not result:
        return None
    
    return UserProfile(
        user_id=result["user_id"],
        languages=json.loads(result["languages"]) if result["languages"] else [],
        visit_goal=result["visit_goal"],
        detail_level=result["detail_level"],
        accessibility_needs=json.loads(result["accessibility_needs"]) if result["accessibility_needs"] else [],
        is_active=bool(result["is_active"]),
        profile_visible=bool(result["profile_visible"]) if result["profile_visible"] is not None else True,
        last_activity_at=result["last_activity_at"],
        created_at=result["created_at"],
    )


# ============================================================================
# Fonctions pour récupérer les statistiques
# ============================================================================

async def get_profile_stats(user_id: str, conn) -> ProfileStats:
    """
    Récupère les statistiques globales pour un utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        
    Returns:
        ProfileStats avec toutes les statistiques
    """
    # Utilisation de la vue user_profile_stats si elle existe
    # Sinon, calcul direct
    query = """
        SELECT 
            up.user_id,
            COUNT(DISTINCT o.id) AS total_observations,
            COUNT(DISTINCT CASE WHEN o.observation_type = 'behavioral' AND o.specific_type = 'resource_view' THEN o.id END) AS total_resource_views,
            COUNT(DISTINCT CASE WHEN o.observation_type = 'behavioral' AND o.specific_type = 'theme_view' THEN o.id END) AS total_theme_views,
            COUNT(DISTINCT CASE WHEN o.observation_type = 'evaluative' THEN o.id END) AS total_evaluations,
            COUNT(DISTINCT CASE WHEN o.observation_type = 'behavioral' AND o.specific_type = 'resource_view' THEN ot_chunk.target_id END) AS total_resources_visited,
            COUNT(DISTINCT ot_theme.target_id) AS total_themes_explored,
            COUNT(DISTINCT ot_knowledge.target_id) AS total_knowledge_items_encountered,
            COUNT(DISTINCT CASE WHEN uks.status = 'demonstrated' THEN uks.knowledge_id END) AS total_knowledge_demonstrated,
            COUNT(DISTINCT CASE WHEN uks.status = 'developing' THEN uks.knowledge_id END) AS total_knowledge_developing,
            COUNT(DISTINCT CASE WHEN uks.status = 'encountered' THEN uks.knowledge_id END) AS total_knowledge_encountered,
            COUNT(DISTINCT CASE WHEN uks.status = 'unknown' THEN uks.knowledge_id END) AS total_knowledge_unknown,
            MIN(o.timestamp) AS first_visit,
            MAX(o.timestamp) AS last_visit,
            up.created_at AS profile_created_at,
            up.last_activity_at AS profile_last_activity
        FROM user_profiles up
        LEFT JOIN observations o ON up.user_id = o.user_id
        LEFT JOIN observation_targets ot_knowledge ON o.id = ot_knowledge.observation_id AND ot_knowledge.target_type = 'knowledge'
        LEFT JOIN observation_targets ot_chunk ON o.id = ot_chunk.observation_id AND ot_chunk.target_type = 'chunk'
        LEFT JOIN observation_targets ot_theme ON o.id = ot_theme.observation_id AND ot_theme.target_type = 'theme'
        LEFT JOIN user_knowledge_states uks ON up.user_id = uks.user_id AND CONCAT(uks.knowledge_id, '') = ot_knowledge.target_id
        WHERE up.user_id = %s
        GROUP BY up.user_id, up.created_at, up.last_activity_at
    """
    
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id,))
        result = await cursor.fetchone()
    
    if not result:
        # Retourner des statistiques vides
        return ProfileStats(user_id=user_id)
    
    return ProfileStats(
        user_id=user_id,
        total_observations=result["total_observations"] or 0,
        total_resource_views=result["total_resource_views"] or 0,
        total_theme_views=result["total_theme_views"] or 0,
        total_evaluations=result["total_evaluations"] or 0,
        total_resources_visited=result["total_resources_visited"] or 0,
        total_themes_explored=result["total_themes_explored"] or 0,
        total_knowledge_items_encountered=result["total_knowledge_items_encountered"] or 0,
        total_knowledge_demonstrated=result["total_knowledge_demonstrated"] or 0,
        total_knowledge_developing=result["total_knowledge_developing"] or 0,
        total_knowledge_encountered=result["total_knowledge_encountered"] or 0,
        total_knowledge_unknown=result["total_knowledge_unknown"] or 0,
        first_visit=result["first_visit"],
        last_visit=result["last_visit"],
        profile_created_at=result["profile_created_at"],
        profile_last_activity=result["profile_last_activity"],
    )


# ============================================================================
# Fonctions pour récupérer les ressources consultées
# ============================================================================

async def get_visited_resources(user_id: str, conn, limit: int = 100) -> List[VisitedResource]:
    """
    Récupère la liste des ressources consultées par l'utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        limit: Nombre maximum de ressources à retourner
        
    Returns:
        Liste de VisitedResource
    """
    query = """
        SELECT 
            tc.id AS chunk_id,
            tc.document_id,
            td.source_type AS resource_type,
            tc.num_page,
            COUNT(DISTINCT o.id) AS view_count,
            MAX(o.timestamp) AS last_viewed_at,
            MIN(o.timestamp) AS first_viewed_at,
            AVG(o.confidence) AS avg_confidence
        FROM observations o
        JOIN observation_targets ot ON o.id = ot.observation_id AND ot.target_type = 'chunk'
        JOIN text_chunks tc ON ot.target_id = tc.id
        LEFT JOIN text_documents td ON tc.document_id = td.id
        WHERE o.user_id = %s 
            AND o.observation_type = 'behavioral' 
            AND o.specific_type = 'resource_view'
        GROUP BY tc.id, tc.document_id, td.source_type, tc.num_page
        ORDER BY last_viewed_at DESC
        LIMIT %s
    """
    
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id, limit))
        results = await cursor.fetchall()
    
    visited_resources = []
    for row in results:
        visited_resources.append(VisitedResource(
            chunk_id=row["chunk_id"],
            document_id=row["document_id"],
            resource_type=row["resource_type"],
            num_page=row["num_page"],
            view_count=row["view_count"] or 0,
            last_viewed_at=row["last_viewed_at"],
            first_viewed_at=row["first_viewed_at"],
            avg_confidence=round(row["avg_confidence"] or 0.0, 2),
        ))
    
    return visited_resources


# ============================================================================
# Fonctions pour récupérer les statistiques par thème
# ============================================================================

async def get_theme_stats(user_id: str, conn, limit: int = 50) -> List[ThemeStats]:
    """
    Récupère les statistiques pour chaque thème exploré par l'utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        limit: Nombre maximum de thèmes à retourner
        
    Returns:
        Liste de ThemeStats
    """
    query = """
        SELECT 
            t.id AS theme_id,
            t.name AS theme_name,
            t.description AS theme_description,
            COALESCE(uit.weight, 0) AS interest_weight,
            COALESCE(uit.confidence, 0) AS interest_confidence,
            COUNT(DISTINCT o.id) AS observation_count,
            COUNT(DISTINCT CASE WHEN o.observation_type = 'behavioral' THEN o.id END) AS behavioral_count,
            COUNT(DISTINCT CASE WHEN o.observation_type = 'evaluative' THEN o.id END) AS evaluative_count,
            COUNT(DISTINCT ki.id) AS knowledge_items_count,
            COUNT(DISTINCT CASE WHEN uks.status = 'demonstrated' THEN uks.knowledge_id END) AS demonstrated_count,
            COUNT(DISTINCT CASE WHEN uks.status = 'developing' THEN uks.knowledge_id END) AS developing_count,
            COUNT(DISTINCT CASE WHEN uks.status = 'encountered' THEN uks.knowledge_id END) AS encountered_count,
            COUNT(DISTINCT CASE WHEN uks.status = 'unknown' THEN uks.knowledge_id END) AS unknown_count,
            MAX(o.timestamp) AS last_interaction_at,
            MIN(o.timestamp) AS first_interaction_at
        FROM themes t
        LEFT JOIN user_interests_themes uit ON t.id = uit.theme_id AND uit.user_id = %s
        LEFT JOIN observations o ON o.user_id = %s
            AND EXISTS (
                SELECT 1 FROM observation_targets ot2 
                WHERE ot2.observation_id = o.id 
                    AND ot2.target_type = 'theme' 
                    AND ot2.target_id = CONCAT(t.id, '')
            )
        LEFT JOIN observation_targets ot ON o.id = ot.observation_id AND ot.target_type = 'theme' AND ot.target_id = CONCAT(t.id, '')
        LEFT JOIN knowledge_item_themes kit ON t.id = kit.theme_id
        LEFT JOIN knowledge_items ki ON kit.knowledge_id = ki.id
        LEFT JOIN user_knowledge_states uks ON %s = uks.user_id AND uks.knowledge_id = ki.id
        WHERE t.id IS NOT NULL
        GROUP BY t.id, t.name, t.description, uit.weight, uit.confidence
        HAVING COUNT(DISTINCT o.id) > 0 OR COALESCE(uit.weight, 0) > 0
        ORDER BY interest_weight DESC, observation_count DESC
        LIMIT %s
    """
    
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id, user_id, user_id, limit))
        results = await cursor.fetchall()
    
    theme_stats = []
    for row in results:
        theme_stats.append(ThemeStats(
            theme_id=row["theme_id"],
            theme_name=row["theme_name"],
            theme_description=row["theme_description"],
            interest_weight=round(row["interest_weight"] or 0.0, 4),
            interest_confidence=round(row["interest_confidence"] or 0.0, 2),
            observation_count=row["observation_count"] or 0,
            behavioral_count=row["behavioral_count"] or 0,
            evaluative_count=row["evaluative_count"] or 0,
            knowledge_items_count=row["knowledge_items_count"] or 0,
            demonstrated_count=row["demonstrated_count"] or 0,
            developing_count=row["developing_count"] or 0,
            encountered_count=row["encountered_count"] or 0,
            unknown_count=row["unknown_count"] or 0,
            last_interaction_at=row["last_interaction_at"],
            first_interaction_at=row["first_interaction_at"],
        ))
    
    return theme_stats


# ============================================================================
# Fonctions pour récupérer les éléments de connaissance par thème
# ============================================================================

async def get_knowledge_by_theme(user_id: str, conn, limit_per_theme: int = 20, view: str = "visitor") -> Dict[str, ThemeKnowledgeGroup]:
    """
    Récupère les éléments de connaissance groupés par thème pour un utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        limit_per_theme: Nombre maximum de connaissances par thème
        
    Returns:
        Dictionnaire avec clé = theme_name et valeur = ThemeKnowledgeGroup
    """
    # Récupérer toutes les connaissances de l'utilisateur avec leurs thèmes
    query = """
        SELECT 
            ki.id AS knowledge_id,
            ki.proposition,
            ki.summary,
            uks.status,
            uks.score,
            uks.confidence,
            uks.uncertainty,
            uks.has_conflict,
            uks.last_interaction_at,
            uks.created_at,
            t.id AS theme_id,
            COALESCE(t.name, 'Sans thème') AS theme_name,
            kit.relevance AS theme_relevance,
            (
                SELECT JSON_ARRAYAGG(
                    JSON_OBJECT(
                        'entity_id', e.id,
                        'entity_name', e.name,
                        'entity_type', e.type,
                        'relevance', kie.relevance
                    )
                )
                FROM knowledge_item_entities kie
                JOIN entities e ON kie.entity_id = e.id
                WHERE kie.knowledge_id = ki.id
            ) AS entities_json,
            (
                SELECT JSON_ARRAYAGG(
                    JSON_OBJECT(
                        'chunk_id', ks.chunk_id,
                        'excerpt', ks.excerpt,
                        'page', ks.page,
                        'confidence', ks.confidence
                    )
                )
                FROM knowledge_sources ks
                WHERE ks.knowledge_id = ki.id
            ) AS sources_json
        FROM user_knowledge_states uks
        JOIN knowledge_items ki ON uks.knowledge_id = ki.id
        LEFT JOIN knowledge_item_themes kit ON ki.id = kit.knowledge_id
        LEFT JOIN themes t ON kit.theme_id = t.id
        WHERE uks.user_id = %s
        ORDER BY t.name, kit.relevance DESC, uks.score DESC
    """
    
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id,))
        results = await cursor.fetchall()
    
    # Preuves (model_evidences) groupées par connaissance, pour l'état affiché + sa preuve
    evidences_by_knowledge = await get_evidences_by_knowledge(user_id, conn)
    now = datetime.now()
    
    # Grouper par thème
    knowledge_by_theme: Dict[str, ThemeKnowledgeGroup] = {}
    
    for row in results:
        theme_name = row["theme_name"]
        
        # Parser les JSON arrays
        entities = []
        if row["entities_json"]:
            entities_data = json.loads(row["entities_json"])
            for e in entities_data:
                entities.append(EntityInfo(
                    entity_id=e.get("entity_id"),
                    entity_name=e.get("entity_name", ""),
                    entity_type=e.get("entity_type", "other"),
                    relevance=e.get("relevance", 1.0)
                ))
        
        sources = []
        if row["sources_json"]:
            sources_data = json.loads(row["sources_json"])
            for s in sources_data:
                sources.append(SourceInfo(
                    chunk_id=s.get("chunk_id"),
                    excerpt=s.get("excerpt"),
                    page=s.get("page"),
                    confidence=s.get("confidence", 1.0),
                ))
        
        status_value = row["status"] or "unknown"
        has_conflict = bool(row.get("has_conflict"))
        uncertainty = row.get("uncertainty")
        evidences = evidences_by_knowledge.get(int(row["knowledge_id"]), [])
        n_concordant = sum(
            1
            for e in evidences
            if e["family"] == "evaluative"
            and e.get("mastery_score") is not None
            and compute_status(float(e["mastery_score"])) == "demonstrated"
        )
        last_interaction_at = row["last_interaction_at"]
        days_since = (now - last_interaction_at).days if last_interaction_at else None
        display = derive_display_state(
            status_value,
            has_conflict=has_conflict,
            n_concordant_evaluations=n_concordant,
            days_since_last_interaction=days_since,
        )
        knowledge_item = KnowledgeItem(
            knowledge_id=row["knowledge_id"],
            proposition=row["proposition"],
            summary=row["summary"],
            status=KnowledgeStatus(status_value),
            score=round(row["score"], 2) if (view == "researcher" and row["score"] is not None) else None,
            confidence=round(row["confidence"] or 0.5, 2),
            display_state=display.value,
            display_label=DISPLAY_STATE_LABELS[display.value],
            explanation=(
                build_explanation(display, row["summary"] or (row["proposition"] or "")[:80], evidences)
                if view == "visitor"
                else None
            ),
            uncertainty=round(float(uncertainty), 2) if uncertainty is not None else None,
            has_conflict=has_conflict,
            last_interaction_at=last_interaction_at,
            created_at=row["created_at"],
            entities=entities,
            sources=sources,
        )
        print(row)
        # Créer ou mettre à jour le groupe de thème
        # TODO : theme_id
        #   Input should be a valid integer [type=int_type, input_value=None, input_type=NoneType]
        if theme_name not in knowledge_by_theme:
            knowledge_by_theme[theme_name] = ThemeKnowledgeGroup(
                theme_id=row["theme_id"],
                theme_name=theme_name,
                knowledge_items=[],
            )
        
        # Limiter le nombre de connaissances par thème
        if len(knowledge_by_theme[theme_name].knowledge_items) < limit_per_theme:
            knowledge_by_theme[theme_name].knowledge_items.append(knowledge_item)
    
    return knowledge_by_theme


# ============================================================================
# Fonctions pour récupérer les observations
# ============================================================================

async def get_observation_type_stats(user_id: str, conn) -> List[ObservationTypeStats]:
    """
    Récupère le nombre d'observations par famille (déclarative, comportementale, évaluative).
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        
    Returns:
        Liste de ObservationTypeStats (une entrée par famille, même à 0)
    """
    query = """
        SELECT 
            observation_type,
            COUNT(*) AS count,
            MAX(timestamp) AS last_at
        FROM observations 
        WHERE user_id = %s 
        GROUP BY observation_type
    """
    
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id,))
        results = await cursor.fetchall()
    
    stats_by_type = {row["observation_type"]: row for row in results}
    
    type_stats = []
    for obs_type in ObservationType:
        row = stats_by_type.get(obs_type.value)
        type_stats.append(ObservationTypeStats(
            observation_type=obs_type,
            count=row["count"] if row else 0,
            last_at=row["last_at"] if row else None,
        ))
    
    return type_stats


async def get_recent_observations(user_id: str, conn, limit: int = 50, include_payloads: bool = False) -> List[ObservationRecord]:
    """
    Récupère les observations les plus récentes d'un utilisateur.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        limit: Nombre maximum d'observations à retourner
        
    Returns:
        Liste de ObservationRecord, triée de la plus récente à la plus ancienne
    """
    query = """
        SELECT 
            o.id AS observation_id,
            o.observation_type,
            o.specific_type,
            o.timestamp,
            o.confidence,
            o.is_raw,
            o.context,
            (
                SELECT GROUP_CONCAT(
                    CONCAT(ot.target_type, ':', ot.target_id, ':', ot.weight)
                    SEPARATOR ','
                )
                FROM observation_targets ot 
                WHERE ot.observation_id = o.id
            ) AS targets_str
        FROM observations o
        WHERE o.user_id = %s
        ORDER BY o.timestamp DESC, o.id DESC
        LIMIT %s
    """
    
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id, limit))
        results = await cursor.fetchall()
    
    if not results:
        return []
    
    # Récupérer les libellés des cibles en une seule requête par type
    target_ids_by_type: Dict[str, set] = {"knowledge": set(), "theme": set(), "entity": set()}
    parsed_targets: List[List[Dict[str, Any]]] = []
    
    for row in results:
        targets = []
        if row["targets_str"]:
            for part in row["targets_str"].split(","):
                pieces = part.split(":")
                if len(pieces) < 2:
                    continue
                target_type, target_id_str = pieces[0], pieces[1]
                try:
                    target_id = int(target_id_str)
                except ValueError:
                    continue
                try:
                    weight = float(pieces[2]) if len(pieces) > 2 else 1.0
                except ValueError:
                    weight = 1.0
                targets.append({"target_type": target_type, "target_id": target_id, "weight": weight})
                if target_type in target_ids_by_type:
                    target_ids_by_type[target_type].add(target_id)
        parsed_targets.append(targets)
    
    labels_by_type: Dict[str, Dict[int, str]] = {}
    label_queries = {
        "knowledge": ("SELECT id, proposition FROM knowledge_items WHERE id IN (%s)", "proposition"),
        "theme": ("SELECT id, name FROM themes WHERE id IN (%s)", "name"),
        "entity": ("SELECT id, name FROM entities WHERE id IN (%s)", "name"),
    }
    
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        for target_type, ids in target_ids_by_type.items():
            if not ids or target_type not in label_queries:
                continue
            query_tpl, label_col = label_queries[target_type]
            placeholders = ", ".join(["%s"] * len(ids))
            await cursor.execute(query_tpl % placeholders, tuple(ids))
            label_rows = await cursor.fetchall()
            labels_by_type[target_type] = {r["id"]: r[label_col] for r in label_rows}
    
    payload_previews: Dict[int, str] = {}
    if include_payloads and results:
        ids = [row["observation_id"] for row in results]
        placeholders = ", ".join(["%s"] * len(ids))
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                f"SELECT observation_id, payload_type, payload FROM observation_payloads WHERE observation_id IN ({placeholders})",
                tuple(ids),
            )
            for prow in await cursor.fetchall():
                try:
                    payload_previews[prow["observation_id"]] = json.dumps(prow["payload"])[:300]
                except (TypeError, ValueError):
                    payload_previews[prow["observation_id"]] = str(prow["payload"])[:300]

    observations = []
    for row, targets in zip(results, parsed_targets):
        target_infos = []
        for t in targets:
            label = labels_by_type.get(t["target_type"], {}).get(t["target_id"])
            target_infos.append(ObservationTargetInfo(
                target_type=t["target_type"],
                target_id=t["target_id"],
                weight=t["weight"],
                target_label=label,
            ))
        
        context = {}
        if row["context"]:
            try:
                context = json.loads(row["context"])
            except (TypeError, ValueError):
                context = {"raw": str(row["context"])}
        
        # Construire un résumé lisible du contexte
        context_parts = []
        for key in ("page", "session_id", "resource_id", "device"):
            if context.get(key) is not None:
                context_parts.append(f"{key}: {context[key]}")
        context_display = " | ".join(context_parts) if context_parts else None
        
        observations.append(ObservationRecord(
            observation_id=row["observation_id"],
            observation_type=ObservationType(row["observation_type"]),
            specific_type=row["specific_type"],
            timestamp=row["timestamp"],
            confidence=round(float(row["confidence"] or 1.0), 2),
            is_raw=bool(row["is_raw"]) if row["is_raw"] is not None else True,
            context=context,
            context_display=context_display,
            targets=target_infos,
            payload_preview=payload_previews.get(row["observation_id"]),
        ))
    
    return observations


# ============================================================================
# Preuves et auditabilité (fonction de lisibilité I : M_u(t) -> R)
# ============================================================================

async def get_evidences_by_knowledge(user_id: str, conn) -> Dict[int, List[Dict[str, Any]]]:
    """
    Preuves du modèle (model_evidences) groupées par connaissance, ordonnées dans le temps.

    Chaque preuve : {observation_id, family, specific_type, timestamp, confidence,
    detail, mastery_score, contribution_note}.
    """
    query = """
        SELECT me.reference_id AS knowledge_id,
               o.id AS observation_id,
               o.observation_type AS family,
               o.specific_type,
               o.timestamp,
               o.confidence,
               me.contribution_note,
               op.payload
        FROM model_evidences me
        JOIN observations o ON o.id = me.observation_id
        LEFT JOIN observation_payloads op ON op.observation_id = o.id AND op.payload_type = 'structured'
        WHERE me.user_id = %s AND me.evidence_type = 'knowledge_state'
        ORDER BY o.timestamp, o.id
    """
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id,))
        rows = await cursor.fetchall()

    result: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        payload = None
        if row.get("payload"):
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                payload = None
        result.setdefault(int(row["knowledge_id"]), []).append({
            "observation_id": row["observation_id"],
            "family": row["family"],
            "specific_type": row["specific_type"],
            "timestamp": row["timestamp"],
            "confidence": row["confidence"],
            "detail": evidence_detail(row["family"], row["specific_type"], payload),
            "mastery_score": payload.get("mastery_score") if payload else None,
            "contribution_note": row.get("contribution_note"),
        })
    return result


async def get_knowledge_state_why(user_id: str, knowledge_id: int, conn) -> Optional[Dict[str, Any]]:
    """
    Auditabilité : reconstitue l'état d'une connaissance depuis les observations
    qui la fondent (« pourquoi ce visiteur est-il classé familiarisé avec k ? »).
    """
    query = """
        SELECT uks.status, uks.score, uks.confidence, uks.uncertainty, uks.has_conflict,
               uks.last_interaction_at, uks.updated_at, ki.proposition, ki.summary
        FROM user_knowledge_states uks
        JOIN knowledge_items ki ON ki.id = uks.knowledge_id
        WHERE uks.user_id = %s AND uks.knowledge_id = %s
    """
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id, knowledge_id))
        row = await cursor.fetchone()
    if not row:
        return None

    evidences = (await get_evidences_by_knowledge(user_id, conn)).get(knowledge_id, [])
    n_concordant = sum(
        1
        for e in evidences
        if e["family"] == "evaluative"
        and e.get("mastery_score") is not None
        and compute_status(float(e["mastery_score"])) == "demonstrated"
    )
    last_interaction_at = row["last_interaction_at"]
    days_since = (datetime.now() - last_interaction_at).days if last_interaction_at else None
    display = derive_display_state(
        row["status"] or "unknown",
        has_conflict=bool(row["has_conflict"]),
        n_concordant_evaluations=n_concordant,
        days_since_last_interaction=days_since,
    )

    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(
            """
            SELECT change_type, old_value, new_value, trigger_observation_id, changed_by, created_at
            FROM user_model_history
            WHERE user_id = %s AND affected_table = 'user_knowledge_states' AND affected_id = %s
            ORDER BY created_at DESC, id DESC
            LIMIT 50
            """,
            (user_id, knowledge_id),
        )
        history_rows = await cursor.fetchall()
    history = []
    for h in history_rows:
        history.append({
            "change_type": h["change_type"],
            "old_value": h["old_value"],
            "new_value": h["new_value"],
            "trigger_observation_id": h["trigger_observation_id"],
            "changed_by": h["changed_by"],
            "created_at": h["created_at"].isoformat() if h["created_at"] else None,
        })

    label_source = row["summary"] or (row["proposition"] or "")[:80]
    return {
        "user_id": user_id,
        "knowledge_id": knowledge_id,
        "proposition": row["proposition"],
        "summary": row["summary"],
        "status": row["status"],
        "score": float(row["score"]) if row["score"] is not None else None,
        "confidence": float(row["confidence"]) if row["confidence"] is not None else None,
        "uncertainty": float(row["uncertainty"]) if row["uncertainty"] is not None else None,
        "has_conflict": bool(row["has_conflict"]),
        "last_interaction_at": last_interaction_at.isoformat() if last_interaction_at else None,
        "display_state": display.value,
        "display_label": DISPLAY_STATE_LABELS[display.value],
        "explanation": build_explanation(display, label_source, evidences),
        "evidences": [
            {
                **e,
                "timestamp": e["timestamp"].isoformat() if hasattr(e["timestamp"], "isoformat") else e["timestamp"],
            }
            for e in evidences
        ],
        "history": history,
    }


async def get_llm_interpretations(user_id: str, conn, limit: int = 50) -> List[Dict[str, Any]]:
    """Interprétations LLM de l'utilisateur (table llm_interpretations) — vue researcher."""
    query = """
        SELECT li.id, li.observation_id, li.model_name, li.model_version, li.model_provider,
               li.interpretation, li.confidence, li.inference_time_ms, li.created_at
        FROM llm_interpretations li
        JOIN observations o ON o.id = li.observation_id
        WHERE o.user_id = %s
        ORDER BY li.created_at DESC, li.id DESC
        LIMIT %s
    """
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id, limit))
        rows = await cursor.fetchall()
    return [
        {
            "id": r["id"],
            "observation_id": r["observation_id"],
            "model_name": r["model_name"],
            "model_version": r["model_version"],
            "model_provider": r["model_provider"],
            "interpretation": r["interpretation"],
            "confidence": float(r["confidence"]) if r["confidence"] is not None else None,
            "inference_time_ms": r["inference_time_ms"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


async def get_model_history(user_id: str, conn, limit: int = 50) -> List[Dict[str, Any]]:
    """Historique des changements du modèle utilisateur (user_model_history) — vue researcher."""
    query = """
        SELECT change_type, affected_table, affected_id, old_value, new_value,
               trigger_observation_id, changed_by, created_at
        FROM user_model_history
        WHERE user_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT %s
    """
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(query, (user_id, limit))
        rows = await cursor.fetchall()
    return [
        {
            "change_type": r["change_type"],
            "affected_table": r["affected_table"],
            "affected_id": r["affected_id"],
            "old_value": r["old_value"],
            "new_value": r["new_value"],
            "trigger_observation_id": r["trigger_observation_id"],
            "changed_by": r["changed_by"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


async def is_profile_visible(user_id: str, conn) -> bool:
    """Consentement du visiteur à la visibilité de son profil (user_profiles.profile_visible)."""
    async with conn.cursor(aiomysql.DictCursor) as cursor:
        await cursor.execute(
            "SELECT profile_visible FROM user_profiles WHERE user_id = %s",
            (user_id,),
        )
        row = await cursor.fetchone()
    if not row:
        return True
    return bool(row["profile_visible"]) if row["profile_visible"] is not None else True


# ============================================================================
# Fonction principale pour récupérer toutes les données du profil
# ============================================================================

async def get_user_profile_data(user_id: str, conn, view: str = "visitor") -> UserProfileResponse:
    """
    Récupère toutes les données nécessaires pour la page de profil.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        
    Returns:
        UserProfileResponse avec toutes les données structurées
    """
    # Récupérer le profil utilisateur
    profile = await get_user_profile(user_id, conn)
    if not profile:
        raise ValueError(f"Utilisateur {user_id} introuvable")
    
    # Récupérer les statistiques
    stats = await get_profile_stats(user_id, conn)
    
    # Récupérer les ressources consultées
    visited_resources = await get_visited_resources(user_id, conn)
    
    # Récupérer les statistiques par thème
    theme_stats = await get_theme_stats(user_id, conn)
    
    # Récupérer les éléments de connaissance par thème
    knowledge_by_theme = await get_knowledge_by_theme(user_id, conn, view=view)
    
    # Récupérer l'état des observations (types et historique récent)
    observation_type_stats = await get_observation_type_stats(user_id, conn)
    recent_observations = await get_recent_observations(user_id, conn, include_payloads=(view == "researcher"))
    
    # Vue researcher : payloads bruts, interprétations LLM et historique du modèle
    llm_interpretations: List[Dict[str, Any]] = []
    model_history: List[Dict[str, Any]] = []
    if view == "researcher":
        llm_interpretations = await get_llm_interpretations(user_id, conn)
        model_history = await get_model_history(user_id, conn)
    
    return UserProfileResponse(
        user_id=user_id,
        profile=profile,
        stats=stats,
        visited_resources=visited_resources,
        theme_stats=theme_stats,
        knowledge_by_theme=knowledge_by_theme,
        observation_type_stats=observation_type_stats,
        recent_observations=recent_observations,
        view=view,
        llm_interpretations=llm_interpretations,
        model_history=model_history,
    )


# ============================================================================
# Fonctions utilitaires pour la gestion du profil
# ============================================================================

async def ensure_user_profile(user_id: str, conn) -> None:
    """
    Crée la ligne user_profiles de l'utilisateur si elle n'existe pas encore.
    
    Conforme au schéma user_knowledge_model.sql (section 4.1) : les valeurs
    par défaut (languages, accessibility_needs) sont posées par MySQL.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
    """
    query = """
        INSERT IGNORE INTO user_profiles (user_id, is_active, last_activity_at)
        VALUES (%s, %s, NOW())
    """
    
    async with conn.cursor() as cursor:
        await cursor.execute(query, (user_id, True))
    
    await conn.commit()


# ============================================================================
# Fonction utilitaire pour vérifier l'existence d'un utilisateur
# ============================================================================

async def user_exists(user_id: str, conn) -> bool:
    """
    Vérifie si un utilisateur existe dans la base de données.
    
    Args:
        user_id: Identifiant de l'utilisateur
        conn: Connexion à la base de données
        
    Returns:
        True si l'utilisateur existe, False sinon
    """
    query = "SELECT 1 FROM user_profiles WHERE user_id = %s LIMIT 1"
    async with conn.cursor() as cursor:
        await cursor.execute(query, (user_id,))
        result = await cursor.fetchone()
    return result is not None
