# Déploiement de l'application web sur Render

Ce guide explique comment déployer **uniquement l'application web** (FastAPI) sur [Render](https://render.com), avec MySQL et Qdrant hébergés sur des services externes.

## Architecture

```
┌─────────────────┐     ┌──────────────────┐     ┌─────────────────┐
│   Render        │────▶│  MySQL externe   │     │  Qdrant externe │
│  (App FastAPI)  │────▶│  (ex: PlanetScale│     │  (ex: Qdrant    │
│  Docker         │     │   ou Aiven)      │     │   Cloud)        │
└─────────────────┘     └──────────────────┘     └─────────────────┘
```

## Fichiers ajoutés pour Render

| Fichier | Rôle |
|---|---|
| `render.yaml` | Configuration du service web Render (blueprint) |
| `Dockerfile.render` | Image Docker optimisée pour Render (CPU uniquement) |
| `docker/app/entrypoint-render.sh` | Script de démarrage adapté à Render (utilise `$PORT`) |
| `.env.render.example` | Exemple des variables d'environnement à configurer |

## Étapes de déploiement

### 1. Préparer les bases de données externes

Avant de déployer l'app, assurez-vous que les bases sont accessibles :

- **PostgreSQL / Supabase** : les tables étant déjà créées dans Supabase, il suffit de renseigner la connexion directe (pooler) :
  ```
  DB_BACKEND=postgres
  DB_HOST=db.xxxxx.supabase.co
  DB_PORT=6543
  DB_NAME=postgres
  DB_USER=postgres
  DB_PASSWORD=<mot de passe>
  ```
  Le wrapper `app/database/postgres.py` (asyncpg) convertit automatiquement les requêtes MySQL existantes (`%s` → `$1`, `ON DUPLICATE KEY` → `ON CONFLICT`, `INSERT IGNORE` → `ON CONFLICT DO NOTHING`, `GROUP_CONCAT` → `STRING_AGG`, etc.) sans modifier le code appelant. Activer via `DB_BACKEND=postgres`.
- **Qdrant** : hébergé sur [Qdrant Cloud](https://cloud.qdrant.io) ou auto-hébergé. Notez `QDRANT_URL` + `QDRANT_API_KEY` (Qdrant Cloud) ou `QDRANT_HOST`/`QDRANT_PORT` (auto-hébergé).

### 2. Créer le service sur Render

**Option A — Blueprint (recommandé)** :
1. Sur Render, cliquez sur **New → Blueprint**.
2. Connectez votre dépôt GitHub `ObaulG/M3C-LLM`.
3. Render détecte automatiquement `render.yaml` et crée le service `m3c-llm-app`.
4. Remplissez les variables marquées `sync: false` (DB_HOST, DB_PASSWORD, clés API, etc.).

**Option B — Manuel** :
1. **New → Web Service**.
2. Sélectionnez le dépôt GitHub.
3. Choisissez **Docker** comme environnement.
4. Indiquez le chemin du Dockerfile : `./Dockerfile.render`.
5. Plan : **Starter** (ou plus selon les besoins).
6. Région : **Frankfurt** (ou la plus proche de vos BDD).

### 3. Configurer les variables d'environnement

Dans le dashboard Render (Environment), ajoutez :

```bash
# Base PostgreSQL/Supabase (tables déjà créées côté Supabase)
DB_BACKEND=postgres
DB_HOST=db.xxxxx.supabase.co
DB_PORT=6543
DB_NAME=postgres
DB_USER=postgres
DB_PASSWORD=<mot_de_passe_supabase>

# Qdrant externe — mode Qdrant Cloud (recommandé) :
QDRANT_URL=https://xxxxx.cloud.qdrant.io
QDRANT_API_KEY=<cle-api-qdrant>
# Ou mode auto-hébergé :
# QDRANT_HOST=<hote-qdrant>
# QDRANT_PORT=6333

# Clés API LLM
MISTRAL_API_KEY=<votre-cle>
GROQ_API_KEY=<votre-cle>
GEMINI_API_KEY=<votre-cle>

# Divers
REQUIRE_USER_MISTRAL_API_KEY=true
SOLR_ENABLED=0
LOCAL_BACKUP_ENABLED=false
LOCAL_BACKUP_ON_SHUTDOWN=false
```

> Render définit automatiquement `PORT` (généralement `10000`). Le script `entrypoint-render.sh` l'utilise pour démarrer uvicorn sur `0.0.0.0:$PORT`.

### 4. Déployer

- Avec le blueprint : cliquez sur **Apply** — Render build et déploie automatiquement.
- En manuel : cliquez sur **Create Web Service**.

Le déploiement prend plusieurs minutes (build Docker + installation des dépendances Python, notamment PyTorch CPU ~2 Go).

### 5. Vérifier

Une fois déployé, l'URL de votre service est du type :
```
https://m3c-llm-app.onrender.com
```

- Documentation API (Swagger) : `https://<votre-service>.onrender.com/docs`
- Healthcheck configuré sur `/docs` dans `render.yaml`.

## Points d'attention

- **Démarrage lent (free tier)** : le plan gratuit Render suspend le service après 15 min d'inactivité ; le premier redémarrage peut prendre 30-60s.
- **Taille du build** : PyTorch CPU + sentence-transformers rendent l'image Docker volumineuse (~3-4 Go). Le build initial est long.
- **Pas de persistance locale** : les répertoires `/app/rag_sessions`, `/app/temp_pdfs`, etc. sont éphémères sur Render. Pour de la persistance, utilisez un [Render Disk](https://render.com/docs/disks) monté sur `/app/data`.
- **Connexion BDD** : si vos BDD externes utilisent TLS, vérifiez que les certificats sont acceptés par `aiomysql` / `qdrant-client`.
- **Qdrant Cloud** : définir `QDRANT_URL` (ex: `https://xxxxx.cloud.qdrant.io`) et `QDRANT_API_KEY`. Si `QDRANT_URL` est défini, il prime sur `QDRANT_HOST`/`QDRANT_PORT`. La clé est passée au `QdrantClient` (paramètre `api_key`) et dans l'en-tête HTTP `api-key` pour les appels REST (snapshots).
