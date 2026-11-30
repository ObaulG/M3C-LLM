-- =============================================================================
-- MIGRATION : interprétabilité constitutive du modèle utilisateur
-- =============================================================================
-- Ajoute si elles manquent (idempotent, compatible MySQL 5.7+ / 8.0 / MariaDB,
-- sans IF NOT EXISTS qui n'existe que depuis MySQL 8.0.29) :
--   - user_knowledge_states.uncertainty  : dispersion des notes des juges LLM
--     (NULL si juge unique : le score du juge LLM ne doit pas être affiché nu)
--   - user_knowledge_states.has_conflict : vrai si déclaration du visiteur et
--     observation évaluative divergent (état affiché dérivé « à clarifier »)
--   - user_profiles.profile_visible      : consentement à la visibilité du profil
-- Preuves tracées dans model_evidences, historique dans user_model_history.
--
-- Utilisation :
--   mysql -h <host> -P <port> -u <user> -p <database> < migrate_interpretability.sql
-- ou, depuis app/ (recommandé, lit la config DB de l'environnement) :
--   python3 -m database.apply_interpretability_migration
-- =============================================================================

SET SQL_MODE = 'STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION';

-- --- user_knowledge_states.uncertainty --------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user_knowledge_states'
             AND COLUMN_NAME = 'uncertainty');
SET @ddl := IF(@c = 0,
    'ALTER TABLE user_knowledge_states ADD COLUMN uncertainty DECIMAL(3,2) DEFAULT NULL AFTER confidence',
    'SELECT ''user_knowledge_states.uncertainty déjà présente'' AS info');
PREPARE s FROM @ddl; EXECUTE s; DEALLOCATE PREPARE s;

-- --- user_knowledge_states.has_conflict --------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user_knowledge_states'
             AND COLUMN_NAME = 'has_conflict');
SET @ddl := IF(@c = 0,
    'ALTER TABLE user_knowledge_states ADD COLUMN has_conflict BOOLEAN NOT NULL DEFAULT FALSE AFTER uncertainty',
    'SELECT ''user_knowledge_states.has_conflict déjà présente'' AS info');
PREPARE s FROM @ddl; EXECUTE s; DEALLOCATE PREPARE s;

-- --- index idx_uks_conflict ---------------------------------------------------
SET @c := (SELECT COUNT(*) FROM information_schema.STATISTICS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user_knowledge_states'
             AND INDEX_NAME = 'idx_uks_conflict');
SET @ddl := IF(@c = 0,
    'CREATE INDEX idx_uks_conflict ON user_knowledge_states (user_id, has_conflict)',
    'SELECT ''index idx_uks_conflict déjà présent'' AS info');
PREPARE s FROM @ddl; EXECUTE s; DEALLOCATE PREPARE s;

-- --- user_profiles.profile_visible --------------------------------------------
-- Consentement à la visibilité du profil (garde-fou éthique : l'ouverture du
-- profil est un traitement de données à finalité explicite, consenti et
-- révocable via POST /profile/api/me/consent).
SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user_profiles'
             AND COLUMN_NAME = 'profile_visible');
SET @ddl := IF(@c = 0,
    'ALTER TABLE user_profiles ADD COLUMN profile_visible BOOLEAN NOT NULL DEFAULT TRUE AFTER is_active',
    'SELECT ''user_profiles.profile_visible déjà présente'' AS info');
PREPARE s FROM @ddl; EXECUTE s; DEALLOCATE PREPARE s;
