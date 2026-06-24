#!/bin/zsh
# Start the AI Video Factory server.
# Kills any existing process on port 8420 first to prevent "address already in use" errors.

PORT=8420

# Kill anything currently holding the port
EXISTING=$(lsof -ti :$PORT 2>/dev/null)
if [[ -n "$EXISTING" ]]; then
  echo "Killing existing process(es) on port $PORT: $EXISTING"
  kill $EXISTING 2>/dev/null
  sleep 1
fi

cd "$(dirname "$0")"
exec .venv/bin/uvicorn app.api.main:app --host 127.0.0.1 --port $PORT
