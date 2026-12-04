#!/usr/bin/env bash
# Starts the WSL2 Server Monitoring Web Application in Ubuntu-22.04
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

if [ ! -f ".env" ] && [ -f ".env.example" ]; then
  cp .env.example .env
  echo "Created .env from .env.example — edit .env to set real DB_USER and DB_PASSWORD matching your VM daemon."
fi

if [ -f ".env" ] && grep -q "change_me_strong_password" ".env"; then
  echo "WARNING: .env still contains placeholder DB_PASSWORD; VM DB auth will stay in Local Fallback Buffer until updated."
fi

PORT="${APP_PORT:-8080}"
echo "Starting WSL2 Server Monitoring Dashboard on http://localhost:${PORT} ..."
exec python3 "$PROJECT_DIR/backend/app.py"
