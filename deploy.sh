#!/usr/bin/env bash
set -euo pipefail

APP="flatline-proxy"
RG="flatline-proxy-rg"
SHA="$(git rev-parse HEAD)"
IMAGE="ghcr.io/tmbskl26-spec/flatline-proxy:${SHA}"
HEALTH_URL="https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io/ops/status"

git push origin main

if [[ "${1:-}" != "--no-wait" ]]; then
  echo "Waiting 90s for GitHub Actions to build ${SHA:0:7}..."
  sleep 90
fi

az containerapp update \
  -n "$APP" -g "$RG" \
  --image "$IMAGE" \
  --set-env-vars "REFRESH_TRIGGER=$(date +%s)" \
  --output none

echo "Live /ops/status:"
curl -sS "$HEALTH_URL"
echo ""
