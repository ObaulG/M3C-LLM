#!/bin/bash
set -e

echo "=========================================="
echo "Démarrage de l'application LLMAgents sur Render"
echo "=========================================="

# Render fournit PORT dynamiquement (généralement 10000)
export API_PORT="${PORT:-10000}"
export API_HOST="0.0.0.0"

# MySQL et Qdrant sont hébergés ailleurs : on utilise les variables d'environnement
export PYTHONASYNCIODEBUG=0
export PYTHONPATH="/app:/app/app${PYTHONPATH:+:$PYTHONPATH}"

echo ""
echo "Variables d'environnement :"
echo "DB_HOST: ${DB_HOST}"
echo "DB_PORT: ${DB_PORT}"
echo "DB_NAME: ${DB_NAME}"
echo "DB_USER: ${DB_USER}"
echo "QDRANT_URL: ${QDRANT_URL:-<non défini, utilise host/port>}"
echo "QDRANT_HOST: ${QDRANT_HOST:-<non défini>}"
echo "QDRANT_PORT: ${QDRANT_PORT}"
echo "QDRANT_API_KEY: ${QDRANT_API_KEY:+<définie>}"
echo "API_HOST: ${API_HOST}"
echo "API_PORT: ${API_PORT}"
echo "LOAD_TORCH: ${LOAD_TORCH:-false}"
echo ""
echo "--- Dump env | grep -iE 'qdrant|^DB_' (valeurs reçues par le conteneur) ---"
env | grep -iE 'qdrant|^DB_' | sed -E 's/(KEY|PASSWORD|SECRET)=.*/\1=<masqué>/' || echo "(aucune variable ne matche)"
echo "--- fin dump ---"
echo ""

echo "Attente de la disponibilité de la base (${DB_HOST}:${DB_PORT})..."
until nc -z -v -w30 "${DB_HOST}" "${DB_PORT}"; do
  echo "La base n'est pas encore prête - attente..."
  sleep 5
done
echo "La base est disponible !"

# Qdrant : si QDRANT_URL est défini (Qdrant Cloud), extraire host/port pour le test TCP
if [ -n "${QDRANT_URL}" ]; then
  _qdrant_hostport=$(echo "${QDRANT_URL}" | sed -E 's|https?://||; s|:[0-9]+(/.*)?$||; s|/.*$||')
  _qdrant_port=$(echo "${QDRANT_URL}" | sed -nE 's|https?://[^:]+:([0-9]+).*|\1|p')
  [ -z "${_qdrant_port}" ] && _qdrant_port=443
elif [ -n "${QDRANT_HOST}" ] && [ "${QDRANT_HOST}" != "qdrant" ]; then
  _qdrant_hostport="${QDRANT_HOST}"
  _qdrant_port="${QDRANT_PORT:-6333}"
else
  echo "ERREUR: QDRANT_URL ou QDRANT_HOST doit être défini (hôte Qdrant externe)."
  echo "QDRANT_URL actuel: '${QDRANT_URL:-<vide>}'"
  echo "QDRANT_HOST actuel: '${QDRANT_HOST:-<vide>}'"
  echo "Exemple Qdrant Cloud: QDRANT_URL=https://xxxxx.cloud.qdrant.io + QDRANT_API_KEY"
  exit 1
fi
echo "Attente de la disponibilité de Qdrant (${_qdrant_hostport}:${_qdrant_port})..."
until nc -z -v -w30 "${_qdrant_hostport}" "${_qdrant_port}"; do
  echo "Qdrant n'est pas encore prêt - attente..."
  sleep 5
done
echo "Qdrant est disponible !"

# Démarrer l'application avec uvicorn
exec python -c "
import asyncio
import os

asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())

import uvicorn

host = os.getenv('API_HOST', '0.0.0.0')
port = int(os.getenv('API_PORT', '10000'))

print(f'Démarrage du serveur sur {host}:{port}')
print(f'Documentation disponible sur http://{host}:{port}/docs')

uvicorn.run(
    'app.api_server:app',
    host=host,
    port=port,
    reload=False,
    log_level='info',
    loop='asyncio'
)
"
