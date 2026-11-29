# Modèle utilisateur, connaissances et observations

## Objectif

Construire un modèle évolutif du visiteur afin d'adapter les contenus, les interactions et les recommandations. Le système ne mesure pas directement l'appropriation : il en estime des **indicateurs observables**, conservés avec leur provenance et leur niveau de confiance.

## 1. Éléments de connaissance

Une ressource documentaire peut contenir plusieurs connaissances atomiques :

```text
Knowledge = {
  id,
  proposition,       // information formulée et vérifiable
  entity_ids[],      // personnes, lieux, œuvres, événements, pratiques…
  theme_ids[],       // thèmes associés
  sources[]          // ressource, extrait/page et URI
}
```

Formellement : `k = (id_k, p_k, E_k, T_k, S_k)`.

- Une **ressource** est le document d'origine ; une **connaissance** est une proposition précise extraite de cette ressource.
- Toute connaissance doit être reliée à au moins une source.
- Les thèmes et entités servent à relier les connaissances, calculer les intérêts et recommander des contenus.

## 2. Observations

Une observation est un événement horodaté et non une conclusion sur le visiteur :

```text
Observation = {
  id, user_id, type, timestamp,
  context,             // session, page, ressource, dispositif
  target_ids[],        // connaissances, thèmes ou entités concernés
  payload,             // donnée brute ou résultat structuré
  confidence           // fiabilité de l'interprétation, de 0 à 1
}
```

Trois familles sont retenues :

| Type | Exemples | Usage principal |
| --- | --- | --- |
| **Déclarative** | langue, objectif de visite, préférence, familiarité déclarée | Paramètres et préférences explicites |
| **Comportementale** | consultation, recherche, clic, temps de lecture, question posée | Estimation prudente des intérêts |
| **Évaluative** | réponse libre, score, éléments corrects/manquants, nouvelle tentative | Estimation de l'état des connaissances |

Les données brutes sont conservées ; toute analyse produite par un LLM est enregistrée comme une interprétation avec le modèle, le prompt et la confiance associés.

## 3. Modèle utilisateur

```text
UserModel = {
  user_id,
  profile: {
    languages[], visit_goal?, detail_level?, accessibility_needs[]
  },
  interests: {
    themes:  [{ id, weight, confidence, evidence_ids[] }],
    entities:[{ id, weight, confidence, evidence_ids[] }]
  },
  knowledge_states: [{
    knowledge_id,
    status,           // unknown | encountered | developing | demonstrated
    score,            // estimation de 0 à 1
    confidence,
    evidence_ids[],
    updated_at
  }],
  updated_at
}
```

Le modèle est **dynamique, explicable et révisable** : chaque valeur dérivée renvoie aux observations qui la justifient.

## 4. Règles minimales de mise à jour

1. Une observation déclarative met à jour le profil ou les préférences ; elle reste modifiable par le visiteur.
2. Une observation comportementale renforce surtout un intérêt. Une consultation seule ne prouve jamais l'acquisition d'une connaissance.
3. Une observation évaluative met à jour l'état des connaissances ; plusieurs observations concordantes augmentent le score et la confiance.
4. Une réponse partielle doit enregistrer les connaissances démontrées et manquantes séparément.
5. Les recommandations ciblent des contenus proches des intérêts, mais peuvent privilégier une connaissance manquante ou en cours d'acquisition.
6. Les informations générées restent reliées aux connaissances et aux sources patrimoniales mobilisées.

## 5. Flux fonctionnel

```text
interaction -> observation -> interprétation -> mise à jour du modèle
            -> sélection d'un contenu ou d'une action de médiation
            -> nouvelle observation
```

À prévoir côté développement : stockage des connaissances et de leurs sources, journal d'observations immuable, projection recalculable du modèle utilisateur, puis service de sélection/recommandation.

## 6. Interprétabilité constitutive (implémentée)

Le modèle ne contient **aucune variable latente** : l'interprétabilité résulte de sa forme.
Les règles de dérivation des états sont documentées et centralisées dans
`app/knowledge/interpretability.py` (servies par `GET /api/interpretability/rules`), selon la
chaîne ontologie -> sources de preuve -> raisonnement -> représentation (Bodily, Kay et al., LAK 2018).

- **Raisonnement** : `compute_status(score)` (seuils 0.8 / 0.5), `declared_status_to_score`,
  `compute_uncertainty` (dispersion des juges LLM, stockée dans `user_knowledge_states.uncertainty`).
- **Preuves** : chaque mise à jour d'état écrit `model_evidences` et `user_model_history`
  (`trigger_observation_id`) -> auditabilité : `GET /profile/api/{user_id}/knowledge/{knowledge_id}/why`.
- **Représentation** : état affiché dérivé (`derive_display_state`) sur l'échelle ordinale
  non_rencontre / expose / expose_a_plusieurs_reprises / familiarise / approprie, plus
  **a_clarifier** en cas de contradiction déclaration vs évaluation (`detect_conflict`,
  `has_conflict`) ; la preuve est affichée avec l'état (`build_explanation`, fonction de
  lisibilité I : M_u(t) -> R).
- **Trois lectures** : `view=visitor` (profil, vocabulaire de familiarité, score masqué) /
  `view=researcher` (`/profile/api/me?view=researcher` : payloads bruts, interprétations LLM,
  historique) / institution : `GET /api/admin/mediation/overview` (agrégats pseudonymisés par
  thème : thèmes rencontrés/inexplorés, conversion exposition -> familiarité).
- **Contestabilité** : `POST /api/knowledge-declarations/declarations` (avec commentaire),
  `GET /api/knowledge-declarations/declarations` ; la réponse indique `has_conflict` et
  l'état affiché dérivé.
- **Consentement** : `user_profiles.profile_visible` + `POST /profile/api/me/consent`
  (observation déclarative traçable) ; les routes `/profile/api/{user_id}/*` renvoient 403
  si le consentement est retiré (propriétaire et admins exceptés).

Migration des bases existantes : `app/database/sql_tables_scripts/migrate_interpretability.sql`
(colonnes `uncertainty`, `has_conflict`, `profile_visible`).
