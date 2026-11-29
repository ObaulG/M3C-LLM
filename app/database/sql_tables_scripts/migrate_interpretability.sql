-- =============================================================================
-- MIGRATION : interprétabilité constitutive du modèle utilisateur
-- =============================================================================
-- Ajoute à user_knowledge_states les colonnes de traçabilité :
--   - uncertainty  : dispersion des notes des juges LLM (NULL si juge unique,
--                    le score du juge LLM ne doit pas être affiché comme valeur nue)
--   - has_conflict : vrai si une déclaration du visiteur contredit une
--                    observation évaluative (l'état affiché dérivé est alors
--                    « à clarifier », jamais un choix arbitraire entre sources)
-- Les preuves sont tracées dans model_evidences et l'historique dans
-- user_model_history (trigger_observation_id).
-- Le script est idempotent (MySQL >= 8.0.29).
--
-- Utilisation :
--   mysql -h <host> -u <user> -p <database> < migrate_interpretability.sql
-- =============================================================================

SET SQL_MODE = 'STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION';

ALTER TABLE user_knowledge_states
    ADD COLUMN IF NOT EXISTS uncertainty DECIMAL(3,2) DEFAULT NULL AFTER confidence,
    ADD COLUMN IF NOT EXISTS has_conflict BOOLEAN NOT NULL DEFAULT FALSE AFTER uncertainty;

CREATE INDEX IF NOT EXISTS idx_uks_conflict ON user_knowledge_states (user_id, has_conflict);

-- Consentement à la visibilité du profil (garde-fou éthique : l'ouverture du
-- profil est un traitement de données à finalité explicite, consenti et
-- révocable par le visiteur via POST /profile/api/me/consent).
ALTER TABLE user_profiles
    ADD COLUMN IF NOT EXISTS profile_visible BOOLEAN NOT NULL DEFAULT TRUE AFTER is_active;
