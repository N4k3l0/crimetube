#!/bin/sh
# Managed by launchd — kills any existing process on port 8420 before starting.
PORT=8420
EXISTING=$(lsof -ti :$PORT 2>/dev/null)
if [ -n "$EXISTING" ]; then
  kill $EXISTING 2>/dev/null
  sleep 1
fi
cd /Users/nakel/Documents/Dev/Crimetube/ai_video_factory
exec .venv/bin/uvicorn app.api.main:app --host 127.0.0.1 --port $PORT
