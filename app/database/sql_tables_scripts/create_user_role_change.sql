-- =============================================================================
-- TABLE : demandes de changement de rôle (user_role_change)
-- =============================================================================
-- Répertorie les demandes des utilisateurs pour obtenir le rôle "moderator"
-- (accès aux pages de gestion de contenu : questions, éléments de
-- connaissance, indexation...).
-- Une ligne par demande ; le message laissé par l'utilisateur est conservé,
-- ainsi que la décision (pending / approved / rejected) et la réponse
-- éventuelle du global_admin qui a traité la demande.
-- Les comptes global_admin restent créés manuellement en base.

CREATE TABLE IF NOT EXISTS user_role_change (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL COMMENT 'Identifiant de la table user (demandeur)',
    requested_role VARCHAR(50) NOT NULL DEFAULT 'moderator' COMMENT 'Rôle demandé (moderator)',
    message TEXT NULL COMMENT 'Message laissé par l’utilisateur pour motiver sa demande',
    status ENUM('pending', 'approved', 'rejected') NOT NULL DEFAULT 'pending' COMMENT 'État de la demande',
    admin_response TEXT NULL COMMENT 'Réponse du global_admin ayant traité la demande',
    created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT 'Date de la demande',
    handled TIMESTAMP NULL DEFAULT NULL COMMENT 'Date de traitement de la demande',
    handled_by INT NULL COMMENT 'Identifiant du global_admin ayant traité la demande',
    CONSTRAINT fk_user_role_change_user FOREIGN KEY (user_id) REFERENCES user (id) ON DELETE CASCADE,
    CONSTRAINT fk_user_role_change_handler FOREIGN KEY (handled_by) REFERENCES user (id) ON DELETE SET NULL,
    INDEX idx_user_role_change_user (user_id),
    INDEX idx_user_role_change_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
