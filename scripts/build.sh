#!/usr/bin/env bash
# Build the React frontend and copy the output into the Python package so that
# `glowfin serve` can serve it as static files from src/glowfin/static/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/frontend"

if [ ! -d node_modules ]; then
    npm ci
fi

npm run build
rm -rf ../src/glowfin/static
cp -r dist ../src/glowfin/static
echo "✓ Frontend built and copied to src/glowfin/static/"
