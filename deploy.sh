#!/usr/bin/env bash
set -euo pipefail
cd /opt/docker-stacks/inkforge

if [ ! -f .env ]; then
  echo "ERROR: .env missing. Copy .env.example to .env and configure it first."
  exit 1
fi

set -a
source .env
set +a

echo ">>> Building InkForge images..."
docker build -t inkforge-studio:latest ./app/studio-api
docker build -t inkforge-worker:latest ./app/media-worker
docker build -t inkforge-reader:latest ./app/public-reader

echo ">>> Deploying Docker Swarm stack: inkforge..."
docker stack deploy -c docker-compose.yml inkforge
docker service ls --filter name=inkforge
