#!/bin/sh
set -e

if [ ! -f /config/config.yaml ]; then
  mkdir -p /config
  cp /app/config.example.yaml /config/config.yaml
fi

if [ -f /opt/pt/src/ptmanager/__init__.py ]; then
  export PYTHONPATH="/opt/pt/src${PYTHONPATH:+:$PYTHONPATH}"
fi

exec python -m ptmanager serve
