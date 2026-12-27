-- Types ENUM Personnalisés pour PostgreSQL
DO $$ BEGIN
    CREATE TYPE entity_type AS ENUM ('person', 'place', 'work', 'event', 'practice', 'other');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE observation_type AS ENUM ('declarative', 'behavioral', 'evaluative');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE payload_type AS ENUM ('raw', 'structured', 'processed', 'llm_interpretation');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE target_type AS ENUM ('knowledge', 'theme', 'entity', 'chunk');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE detail_level AS ENUM ('beginner', 'intermediate', 'advanced', 'expert');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE knowledge_status AS ENUM ('unknown', 'encountered', 'developing', 'demonstrated');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE evidence_type AS ENUM ('profile', 'interest_theme', 'interest_entity', 'knowledge_state');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE change_type AS ENUM ('profile_update', 'interest_added', 'interest_updated', 'interest_removed',
                     'knowledge_state_changed', 'model_recalculated');
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Fonction trigger pour mettre à jour updated_at automatiquement
CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TABLE IF NOT EXISTS entities (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    type entity_type NOT NULL,
    description TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

DROP TRIGGER IF EXISTS trigger_entities_updated_at ON entities;
CREATE TRIGGER trigger_entities_updated_at
    BEFORE UPDATE ON entities
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

CREATE TABLE IF NOT EXISTS themes (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    description TEXT,
    parent_id INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (parent_id) REFERENCES themes(id) ON DELETE SET NULL
);

DROP TRIGGER IF EXISTS trigger_themes_updated_at ON themes;
CREATE TRIGGER trigger_themes_updated_at
    BEFORE UPDATE ON themes
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

CREATE INDEX IF NOT EXISTS idx_themes_parent ON themes(parent_id);

CREATE TABLE IF NOT EXISTS knowledge_items (
    id SERIAL PRIMARY KEY,
    proposition TEXT NOT NULL,
    summary VARCHAR(1000),
    is_verified BOOLEAN DEFAULT FALSE,
    verification_notes TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

DROP TRIGGER IF EXISTS trigger_knowledge_items_updated_at ON knowledge_items;
CREATE TRIGGER trigger_knowledge_items_updated_at
    BEFORE UPDATE ON knowledge_items
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

CREATE TABLE IF NOT EXISTS knowledge_item_entities (
    knowledge_id INT NOT NULL,
    entity_id INT NOT NULL,
    relevance DECIMAL(5,4) DEFAULT 1.0,
    PRIMARY KEY (knowledge_id, entity_id),
    FOREIGN KEY (knowledge_id) REFERENCES knowledge_items(id) ON DELETE CASCADE,
    FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_kie_knowledge ON knowledge_item_entities(knowledge_id);
CREATE INDEX IF NOT EXISTS idx_kie_entity ON knowledge_item_entities(entity_id);

CREATE TABLE IF NOT EXISTS knowledge_item_themes (
    knowledge_id INT NOT NULL,
    theme_id INT NOT NULL,
    relevance DECIMAL(5,4) DEFAULT 1.0,
    PRIMARY KEY (knowledge_id, theme_id),
    FOREIGN KEY (knowledge_id) REFERENCES knowledge_items(id) ON DELETE CASCADE,
    FOREIGN KEY (theme_id) REFERENCES themes(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_kit_knowledge ON knowledge_item_themes(knowledge_id);
CREATE INDEX IF NOT EXISTS idx_kit_theme ON knowledge_item_themes(theme_id);

CREATE TABLE IF NOT EXISTS knowledge_sources (
    id SERIAL PRIMARY KEY,
    knowledge_id INT NOT NULL,
    chunk_id VARCHAR(255) NOT NULL,
    excerpt TEXT,
    page VARCHAR(100),
    uri VARCHAR(1000),
    confidence DECIMAL(3,2) DEFAULT 1.0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (knowledge_id) REFERENCES knowledge_items(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_ks_knowledge ON knowledge_sources(knowledge_id);
CREATE INDEX IF NOT EXISTS idx_ks_chunk ON knowledge_sources(chunk_id);
CREATE UNIQUE INDEX IF NOT EXISTS uk_knowledge_chunk_excerpt ON knowledge_sources(knowledge_id, chunk_id, md5(excerpt));

CREATE TABLE IF NOT EXISTS knowledge_item_questions (
    knowledge_id INT NOT NULL,
    question_id INT NOT NULL,
    relevance DECIMAL(5,4) DEFAULT 1.0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (knowledge_id, question_id),
    FOREIGN KEY (knowledge_id) REFERENCES knowledge_items(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_kiq_knowledge ON knowledge_item_questions(knowledge_id);
CREATE INDEX IF NOT EXISTS idx_kiq_question ON knowledge_item_questions(question_id);

CREATE TABLE IF NOT EXISTS observations (
    id BIGSERIAL PRIMARY KEY,
    user_id VARCHAR(100) NOT NULL,
    observation_type observation_type NOT NULL,
    specific_type VARCHAR(100) NOT NULL,
    timestamp TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    context JSONB NOT NULL,
    confidence DECIMAL(3,2) DEFAULT 1.0,
    is_raw BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_observations_user ON observations(user_id);
CREATE INDEX IF NOT EXISTS idx_observations_type ON observations(observation_type);
CREATE INDEX IF NOT EXISTS idx_observations_specific_type ON observations(specific_type);
CREATE INDEX IF NOT EXISTS idx_observations_timestamp ON observations(timestamp);
CREATE INDEX IF NOT EXISTS idx_observations_user_timestamp ON observations(user_id, timestamp);

CREATE TABLE IF NOT EXISTS observation_payloads (
    observation_id BIGINT NOT NULL,
    payload_type payload_type NOT NULL,
    payload JSONB NOT NULL,
    metadata JSONB,
    PRIMARY KEY (observation_id, payload_type),
    FOREIGN KEY (observation_id) REFERENCES observations(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS observation_targets (
    observation_id BIGINT NOT NULL,
    target_type target_type NOT NULL,
    target_id VARCHAR(255) NOT NULL,
    weight DECIMAL(5,4) DEFAULT 1.0,
    PRIMARY KEY (observation_id, target_type, target_id),
    FOREIGN KEY (observation_id) REFERENCES observations(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_ot_observation ON observation_targets(observation_id);
CREATE INDEX IF NOT EXISTS idx_ot_target ON observation_targets(target_type, target_id);

CREATE TABLE IF NOT EXISTS llm_interpretations (
    id SERIAL PRIMARY KEY,
    observation_id BIGINT NOT NULL,
    model_name VARCHAR(100) NOT NULL,
    model_version VARCHAR(50),
    model_provider VARCHAR(50),
    prompt TEXT NOT NULL,
    temperature DECIMAL(5,2),
    interpretation JSONB NOT NULL,
    confidence DECIMAL(3,2) NOT NULL,
    inference_time_ms INT,
    token_count_prompt INT,
    token_count_completion INT,
    total_cost DECIMAL(10,6),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (observation_id) REFERENCES observations(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_li_observation ON llm_interpretations(observation_id);
CREATE INDEX IF NOT EXISTS idx_li_model ON llm_interpretations(model_name);
CREATE INDEX IF NOT EXISTS idx_li_created ON llm_interpretations(created_at);

CREATE TABLE IF NOT EXISTS user_profiles (
    user_id VARCHAR(100) PRIMARY KEY,
    languages JSONB DEFAULT '[]'::jsonb,
    visit_goal TEXT,
    detail_level detail_level,
    accessibility_needs JSONB DEFAULT '[]'::jsonb,
    preferences JSONB,
    is_active BOOLEAN DEFAULT TRUE,
    profile_visible BOOLEAN NOT NULL DEFAULT TRUE,
    last_activity_at TIMESTAMP NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

DROP TRIGGER IF EXISTS trigger_user_profiles_updated_at ON user_profiles;
CREATE TRIGGER trigger_user_profiles_updated_at
    BEFORE UPDATE ON user_profiles
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

CREATE TABLE IF NOT EXISTS user_interests_themes (
    user_id VARCHAR(100) NOT NULL,
    theme_id INT NOT NULL,
    weight DECIMAL(5,4) DEFAULT 0.5,
    confidence DECIMAL(3,2) DEFAULT 0.5,
    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, theme_id),
    FOREIGN KEY (user_id) REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    FOREIGN KEY (theme_id) REFERENCES themes(id) ON DELETE CASCADE
);

DROP TRIGGER IF EXISTS trigger_uit_updated_at ON user_interests_themes;
CREATE TRIGGER trigger_uit_updated_at
    BEFORE UPDATE ON user_interests_themes
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

CREATE INDEX IF NOT EXISTS idx_uit_user ON user_interests_themes(user_id);
CREATE INDEX IF NOT EXISTS idx_uit_theme ON user_interests_themes(theme_id);
CREATE INDEX IF NOT EXISTS idx_uit_weight ON user_interests_themes(user_id, weight);

CREATE TABLE IF NOT EXISTS user_interests_entities (
    user_id VARCHAR(100) NOT NULL,
    entity_id INT NOT NULL,
    weight DECIMAL(5,4) DEFAULT 0.5,
    confidence DECIMAL(3,2) DEFAULT 0.5,
    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, entity_id),
    FOREIGN KEY (user_id) REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE CASCADE
);

DROP TRIGGER IF EXISTS trigger_uie_updated_at ON user_interests_entities;
CREATE TRIGGER trigger_uie_updated_at
    BEFORE UPDATE ON user_interests_entities
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

CREATE INDEX IF NOT EXISTS idx_uye_user ON user_interests_entities(user_id);
CREATE INDEX IF NOT EXISTS idx_uye_entity ON user_interests_entities(entity_id);
CREATE INDEX IF NOT EXISTS idx_uye_weight ON user_interests_entities(user_id, weight);

CREATE TABLE IF NOT EXISTS user_knowledge_states (
    user_id VARCHAR(100) NOT NULL,
    knowledge_id INT NOT NULL,
    status knowledge_status NOT NULL DEFAULT 'unknown',
    score DECIMAL(3,2) DEFAULT 0.0,
    confidence DECIMAL(3,2) DEFAULT 0.5,
    uncertainty DECIMAL(3,2) DEFAULT NULL,
    has_conflict BOOLEAN NOT NULL DEFAULT FALSE,
    last_interaction_at TIMESTAMP NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, knowledge_id),
    FOREIGN KEY (user_id) REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    FOREIGN KEY (knowledge_id) REFERENCES knowledge_items(id) ON DELETE CASCADE
);

DROP TRIGGER IF EXISTS trigger_uks_updated_at ON user_knowledge_states;
CREATE TRIGGER trigger_uks_updated_at
    BEFORE UPDATE ON user_knowledge_states
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

CREATE INDEX IF NOT EXISTS idx_uks_user ON user_knowledge_states(user_id);
CREATE INDEX IF NOT EXISTS idx_uks_knowledge ON user_knowledge_states(knowledge_id);
CREATE INDEX IF NOT EXISTS idx_uks_status ON user_knowledge_states(user_id, status);
CREATE INDEX IF NOT EXISTS idx_uks_score ON user_knowledge_states(user_id, score);
CREATE INDEX IF NOT EXISTS idx_uks_conflict ON user_knowledge_states(user_id, has_conflict);

CREATE TABLE IF NOT EXISTS model_evidences (
    user_id VARCHAR(100) NOT NULL,
    evidence_type evidence_type NOT NULL,
    reference_id INT NOT NULL,
    observation_id BIGINT NOT NULL,
    weight DECIMAL(5,4) DEFAULT 1.0,
    contribution_note TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, evidence_type, reference_id, observation_id),
    FOREIGN KEY (user_id) REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    FOREIGN KEY (observation_id) REFERENCES observations(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_me_user ON model_evidences(user_id);
CREATE INDEX IF NOT EXISTS idx_me_evidence_type ON model_evidences(evidence_type);
CREATE INDEX IF NOT EXISTS idx_me_observation ON model_evidences(observation_id);
CREATE INDEX IF NOT EXISTS idx_me_reference ON model_evidences(evidence_type, reference_id);

CREATE TABLE IF NOT EXISTS user_sessions (
    session_id VARCHAR(100) PRIMARY KEY,
    user_id VARCHAR(100) NOT NULL,
    device_type VARCHAR(50),
    user_agent VARCHAR(500),
    ip_address VARCHAR(45),
    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    ended_at TIMESTAMP NULL,
    is_active BOOLEAN DEFAULT TRUE,
    duration_seconds INT,
    metadata JSONB,
    FOREIGN KEY (user_id) REFERENCES user_profiles(user_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_started ON user_sessions(started_at);
CREATE INDEX IF NOT EXISTS idx_sessions_active ON user_sessions(user_id, is_active);

CREATE TABLE IF NOT EXISTS user_model_history (
    id BIGSERIAL PRIMARY KEY,
    user_id VARCHAR(100) NOT NULL,
    change_type change_type NOT NULL,
    affected_table VARCHAR(50) NOT NULL,
    affected_id INT,
    old_value JSONB,
    new_value JSONB,
    trigger_observation_id BIGINT,
    changed_by VARCHAR(50),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    FOREIGN KEY (trigger_observation_id) REFERENCES observations(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_umh_user ON user_model_history(user_id);
CREATE INDEX IF NOT EXISTS idx_umh_change_type ON user_model_history(change_type);
CREATE INDEX IF NOT EXISTS idx_umh_created ON user_model_history(created_at);
CREATE INDEX IF NOT EXISTS idx_umh_trigger_obs ON user_model_history(trigger_observation_id);

DROP VIEW IF EXISTS user_complete_model;
CREATE VIEW user_complete_model AS
SELECT
    up.user_id,
    up.languages,
    up.visit_goal,
    up.detail_level,
    up.accessibility_needs,
    up.preferences,
    up.is_active,
    up.last_activity_at,
    up.created_at as profile_created_at,
    up.updated_at as profile_updated_at,
    (
        SELECT jsonb_agg(
            jsonb_build_object(
                'theme_id', uit.theme_id,
                'theme_name', t.name,
                'weight', uit.weight,
                'confidence', uit.confidence,
                'last_updated', uit.last_updated
            )
        )
        FROM user_interests_themes uit
        JOIN themes t ON uit.theme_id = t.id
        WHERE uit.user_id = up.user_id
    ) AS theme_interests,
    (
        SELECT jsonb_agg(
            jsonb_build_object(
                'entity_id', uie.entity_id,
                'entity_name', e.name,
                'entity_type', e.type,
                'weight', uie.weight,
                'confidence', uie.confidence,
                'last_updated', uie.last_updated
            )
        )
        FROM user_interests_entities uie
        JOIN entities e ON uie.entity_id = e.id
        WHERE uie.user_id = up.user_id
    ) AS entity_interests,
    (
        SELECT jsonb_agg(
            jsonb_build_object(
                'knowledge_id', uks.knowledge_id,
                'proposition', ki.proposition,
                'summary', ki.summary,
                'status', uks.status,
                'score', uks.score,
                'confidence', uks.confidence,
                'uncertainty', uks.uncertainty,
                'has_conflict', uks.has_conflict,
                'last_interaction_at', uks.last_interaction_at,
                'created_at', uks.created_at,
                'updated_at', uks.updated_at
            )
        )
        FROM user_knowledge_states uks
        JOIN knowledge_items ki ON uks.knowledge_id = ki.id
        WHERE uks.user_id = up.user_id
    ) AS knowledge_states
FROM user_profiles up;

DROP VIEW IF EXISTS user_recent_observations;
CREATE VIEW user_recent_observations AS
SELECT
    o.user_id,
    o.id as observation_id,
    o.observation_type,
    o.specific_type,
    o.timestamp,
    o.confidence,
    o.context,
    (
        SELECT jsonb_agg(
            jsonb_build_object(
                'payload_type', op.payload_type,
                'payload', op.payload
            )
        )
        FROM observation_payloads op
        WHERE op.observation_id = o.id
    ) AS payloads,
    (
        SELECT jsonb_agg(
            jsonb_build_object(
                'target_type', ot.target_type,
                'target_id', ot.target_id,
                'weight', ot.weight
            )
        )
        FROM observation_targets ot
        WHERE ot.observation_id = o.id
    ) AS targets
FROM observations o
ORDER BY o.user_id, o.timestamp DESC;

DROP VIEW IF EXISTS knowledge_by_themes;
CREATE VIEW knowledge_by_themes AS
SELECT
    t.id as theme_id,
    t.name as theme_name,
    t.description as theme_description,
    ki.id as knowledge_id,
    ki.proposition,
    ki.summary,
    kit.relevance as theme_relevance,
    (
        SELECT jsonb_agg(
            jsonb_build_object(
                'entity_id', e.id,
                'entity_name', e.name,
                'entity_type', e.type,
                'relevance', kie.relevance
            )
        )
        FROM knowledge_item_entities kie
        JOIN entities e ON kie.entity_id = e.id
        WHERE kie.knowledge_id = ki.id
    ) AS related_entities,
    (
        SELECT jsonb_agg(
            jsonb_build_object(
                'chunk_id', ks.chunk_id,
                'excerpt', ks.excerpt,
                'page', ks.page,
                'confidence', ks.confidence
            )
        )
        FROM knowledge_sources ks
        WHERE ks.knowledge_id = ki.id
    ) AS sources
FROM knowledge_item_themes kit
JOIN themes t ON kit.theme_id = t.id
JOIN knowledge_items ki ON kit.knowledge_id = ki.id
ORDER BY t.name, kit.relevance DESC, ki.id;
