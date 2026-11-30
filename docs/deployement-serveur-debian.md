# Déploiement de M3C-LLM sur un serveur Debian

Ce guide décrit une installation complète de M3C-LLM sur un serveur Debian, avec :

- l'application et **Qdrant en conteneurs Docker** (via `docker compose`) ;
- une **base MySQL externe** installée localement sur le serveur (hors Docker) — le service `mysql` du compose n'est pas utilisé ;
- l'installation dans le dossier `/srv/M3C-LLM`.

Pour un tutoriel Docker générique (notamment avec MySQL en conteneur et import de dump), voir [docker/README.md](../docker/README.md).

---

## 1. Prérequis

Sur le serveur :

- Debian (une version supportée, ex. Debian 12 « bookworm ») ;
- **Docker Engine** et le plugin **Docker Compose v2** (commande `docker compose`, pas `docker-compose`) :
  ```bash
  docker --version          # 20.10 minimum
  docker compose version    # v2.x
  ```
  Installation : https://docs.docker.com/engine/install/debian/
- **git** ;
- **MySQL 8** installé et fonctionnel en local (service `mysql` du serveur, hors Docker) ;
- ~10 Go d'espace disque disponibles.

Vérifiez que le service MySQL local tourne :

```bash
sudo systemctl status mysql
```

## 2. Créer le dossier et cloner le dépôt

```bash
sudo mkdir -p /srv/M3C-LLM
sudo chown $USER: /srv/M3C-LLM
cd /srv/M3C-LLM
git clone https://github.com/ObaulG/M3C-LLM .
```

> **Note** : le point final est important. Sans lui, `git clone` crée un sous-dossier
> `M3C-LLM` supplémentaire (on obtiendrait `/srv/M3C-LLM/M3C-LLM`).

Si le clone a déjà été fait dans le mauvais dossier :

```bash
cd /srv
mv M3C-LLM/M3C-LLM/* M3C-LLM/M3C-LLM/.[!.]* M3C-LLM/ 2>/dev/null
rmdir M3C-LLM/M3C-LLM
```

## 3. Configurer le fichier `.env`

```bash
cp .env.example .env
nano .env
```

### Variables principales

| Variable | Exemple / défaut | Description |
|----------|------------------|-------------|
| `DB_HOST` | voir ci-dessous | Hôte MySQL **tel que vu depuis le conteneur** `app` |
| `DB_PORT` | `3306` | Port MySQL |
| `DB_NAME` | `m3c_database` | Nom de la base M3C |
| `DB_USER` | — | Utilisateur MySQL |
| `DB_PASSWORD` | — | Mot de passe MySQL |
| `QDRANT_HOST` | `qdrant` | Ne pas changer (nom du service compose) |
| `QDRANT_PORT` | `6333` | Ne pas changer |
| `API_PORT` | `8000` | Port de l'application |
| `MISTRAL_API_KEY` | — | Clé Mistral du serveur |
| `GROQ_API_KEY` / `GEMINI_API_KEY` | `""` | Facultatives (mettre `GROQ_API_KEY=""` évite un warning au lancement) |
| `REQUIRE_USER_MISTRAL_API_KEY` | `false` | `false` : la clé du serveur sert pour tous ; `true` : chaque utilisateur fournit sa clé |

### Le piège de `DB_HOST` : joindre le MySQL local depuis un conteneur

Dans un conteneur, `localhost` et `127.0.0.1` désignent **le conteneur lui-même**, pas le
serveur. La base MySQL locale du serveur doit donc être désignée par une adresse qui
désigne le serveur hôte. Deux options :

- **l'IP du pont Docker** (par défaut `172.17.0.1`) : `DB_HOST=172.17.0.1` ;
- **l'IP réseau du serveur** (ex. `192.168.1.10`) si le serveur a une IP fixe.

Côté MySQL, deux points sont alors obligatoires :

1. **Écouter sur autre chose que 127.0.0.1** : dans `/etc/mysql/mysql.conf.d/mysqld.cnf`,
   positionner `bind-address = 0.0.0.0` (ou l'IP du serveur), puis `sudo systemctl restart mysql`.
   Protéger ensuite l'accès (pare-feu, utilisateur limité à la base).
2. **Autoriser l'utilisateur MySQL depuis le réseau Docker** :
   ```sql
   CREATE USER IF NOT EXISTS 'mon_user'@'172.17.0.0/255.240.0.0'
     IDENTIFIED BY 'mon_mot_de_passe';
   GRANT ALL PRIVILEGES ON m3c_database.* TO 'mon_user'@'172.17.0.0/255.240.0.0';
   FLUSH PRIVILEGES;
   ```
   (L'adresse `172.17.0.0/255.240.0.0` couvre les réseaux des ponts Docker. Adapter
   l'utilisateur, le mot de passe et la base selon votre configuration.)

> **Vérification rapide** : depuis le serveur, `mysql -h 172.17.0.1 -u <user> -p <base>`
> doit fonctionner avant de lancer les conteneurs.

## 4. Lancer les conteneurs

```bash
cd /srv/M3C-LLM
docker compose up -d --build
```

Le service `mysql` du `docker-compose.yml` est en **opt-in** (profil `local-db`) : sans
`--profile local-db`, il n'est pas démarré. Seuls ces services sont créés :

1. **qdrant** (`llmagents-qdrant`) : Qdrant v1.18.0, ports 6333 (REST) et 6334 (gRPC),
   données persistées dans le volume `qdrant_data` ;
2. **qdrant-init** (`llmagents-qdrant-init`) : conteneur one-shot qui crée les
   collections Qdrant attendues, puis s'arrête (`Exit 0` : c'est normal) ;
3. **app** (`llmagents-app`) : l'application FastAPI, port 8000. Elle attend que MySQL
   (`DB_HOST`) et Qdrant soient joignables avant de servir.

Le premier `--build` peut prendre plusieurs minutes (téléchargement des dépendances
Python). Les suivants utilisent le cache Docker.

## 5. Vérifier le déploiement

```bash
# État des conteneurs
docker compose ps
# Attendu : llmagents-qdrant « Up (healthy) », llmagents-qdrant-init « Exit 0 »,
# llmagents-app « Up »

# Qdrant
curl -f http://localhost:6333/readyz          # {"result":{"ready":true}}
curl http://localhost:6333/collections         # liste des collections

# Application
curl -f http://localhost:8000/                 # l'application répond
```

Interface web : `http://127.0.0.1:8000/` depuis le serveur (`/docs` pour la
documentation API). Selon la version du compose, le port 8000 n'est publié que
sur `127.0.0.1` : l'accès depuis l'extérieur passe par le reverse proxy Apache
(voir section 8).

## 6. Exploitation au quotidien

Toutes les commandes se lancent depuis `/srv/M3C-LLM`.

```bash
docker compose logs -f              # tous les logs
docker compose logs -f app          # logs de l'application
docker compose logs -f qdrant       # logs de Qdrant

docker compose stop                 # arrêter les conteneurs
docker compose start                # redémarrer

docker compose down                 # arrêter et supprimer les conteneurs
                                    # (les volumes qdrant_data etc. sont conservés)

docker compose up -d --build        # redémarrer après modification du code
docker compose pull && docker compose up -d --build   # mise à jour des images

git pull && docker compose up -d --build              # mise à jour du dépôt
```

> **Supprimer les volumes** (`qdrant_data`, `mysql_data`) : `docker compose down -v`.
> Cela efface les vecteurs Qdrant : les collections seront recréées vides par
> `qdrant-init` et les documents devront être réindexés. Ne le faites que pour
> repartir de zéro.

### Mise à jour du code

```bash
cd /srv/M3C-LLM
git pull
docker compose up -d --build
```

## 7. Dépannage

### `llmagents-qdrant` reste « unhealthy » ou `dependency qdrant failed to start`

Vérifier les logs : `docker compose logs qdrant`.

- **Qdrant démarre mais reste `unhealthy`** : l'image officielle `qdrant/qdrant` ne
  contient ni `curl` ni `wget`. Le healthcheck du compose utilise un test TCP bash
  (`bash -c ':> /dev/tcp/127.0.0.1:6333'`). Sur une version antérieure du dépôt, un
  healthcheck basé sur `curl` faisait échouer la chaîne de démarrage
  (`qdrant-init` et `app` jamais lancés) — mettre à jour le dépôt corrige le problème.
- **Port 6333 déjà occupé** : un ancien conteneur ou service Qdrant tourne encore :
  ```bash
  ss -tlnp | grep 6333
  docker ps -a | grep -i qdrant
  docker rm -f <ancien_conteneur>
  ```
- **Volume `qdrant_data` incompatible** (issu d'une très ancienne installation) :
  ```bash
  docker compose down -v   # efface les vecteurs — prévoir une réindexation
  docker compose up -d --build
  ```

### `app` boucle sur « MySQL n'est pas encore prêt »

C'est presque toujours `DB_HOST` :

- `docker compose logs app` doit afficher l'hôte testé (`DB_HOST: ...`) ;
- depuis le serveur : `mysql -h <DB_HOST> -P 3306 -u <DB_USER> -p` ;
- vérifier `bind-address` de MySQL et les droits de l'utilisateur depuis le réseau
  Docker (voir section 3).

### Le build échoue sur `COPY .env .`

Les versions antérieures du `Dockerfile` copiaient le `.env` dans l'image alors que le
`.dockerignore` l'exclut du contexte. Le correctif est présent sur `main` : faire un
`git pull` supprime l'erreur. (La configuration est injectée via l'`environment` du
compose ; le `.env` n'a jamais besoin d'être dans l'image.)

### `GROQ_API_KEY variable is not set` / `the attribute version is obsolete`

Deux avertissements sans gravité. Ajouter `GROQ_API_KEY=""` dans le `.env` fait
disparaître le premier ; le second est lié à la ligne `version:` du compose et peut
être ignoré.

### Tables manquantes dans la base MySQL externe

Sur une base externe, Docker ne crée ni n'initialise rien. Si des tables du projet
manquent :

```bash
mysql -h <DB_HOST> -u <DB_USER> -p <DB_NAME> < docker/mysql/migrate_missing_tables.sql
```

## 8. Exposition publique via le reverse proxy Apache

Le serveur M3C utilise déjà **Apache** comme frontal : l'application s'y intègre
sans proxy supplémentaire (pas de Traefik/Caddy). Le `docker-compose.yml` publie
les ports des conteneurs uniquement sur `127.0.0.1` ; seul Apache expose
publiquement l'application (vhost `proxy` vers `http://127.0.0.1:8000/`,
timeouts étendus pour les réponses LLM, `SetEnv no-gzip` pour le streaming SSE).

Configuration complète : voir [docker/README.md](../docker/README.md), section
« Déploiement derrière Apache (serveur M3C) ».

## 9. Sécurité (production)

- Ne pas exposer les ports Qdrant (6333/6334) au-delà du serveur : ne pas
  retirer la liaison `127.0.0.1` du `docker-compose.yml` — l'application
  communique avec Qdrant via le réseau Docker interne.
- Restreindre `bind-address` de MySQL au strict nécessaire (pare-feu) et limiter les
  privilèges de l'utilisateur MySQL à la seule base du projet.
- Le fichier `.env` contient des secrets : ne jamais le committer (il est déjà dans
  le `.gitignore`).
- Pour une interface publique, placer un reverse proxy (Apache/Nginx) avec TLS devant
  le port 8000.
