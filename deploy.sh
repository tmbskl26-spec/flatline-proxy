#!/usr/bin/env bash
set -euo pipefail

APP="flatline-proxy"
RG="flatline-proxy-rg"
REPO="tmbskl26-spec/flatline-proxy"
SHA="$(git rev-parse HEAD)"
HEALTH_URL="https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io/ops/status"

git push origin main

if [[ "${1:-}" != "--no-wait" ]]; then
  echo "Waiting for GitHub Actions build of ${SHA:0:7}..."
  if command -v gh >/dev/null 2>&1; then
    RUN_ID=""
    for _ in $(seq 1 12); do
      RUN_ID="$(gh run list --repo "$REPO" --workflow="Build and Push Proxy to GHCR" --commit "$SHA" --limit 1 --json databaseId -q '.[0].databaseId' 2>/dev/null || true)"
      [[ -n "$RUN_ID" ]] && break
      sleep 5
    done
    if [[ -n "$RUN_ID" ]]; then
      gh run watch "$RUN_ID" --repo "$REPO" --exit-status
    else
      echo "Could not find workflow run ID for ${SHA:0:7}; waiting 90s..."
      sleep 90
    fi
  else
    echo "gh CLI not found; waiting 90s..."
    sleep 90
  fi
fi

# Resolve immutable manifest digest (avoids GHCR tag lookup hiccups on Azure Container Apps)
TOK="$(curl -fsSL "https://ghcr.io/token?service=ghcr.io&scope=repository:${REPO}:pull" | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])")"
DIG="$(curl -fsSI \
  -H "Authorization: Bearer ${TOK}" \
  -H "Accept: application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.docker.distribution.manifest.v2+json" \
  "https://ghcr.io/v2/${REPO}/manifests/${SHA}" \
  | awk -F': ' 'tolower($1)=="docker-content-digest"{gsub(/\r/,"",$2); print $2}')"

if [[ -z "$DIG" ]]; then
  echo "ERROR: Could not resolve GHCR digest for ${SHA}" >&2
  exit 1
fi

IMAGE="ghcr.io/${REPO}@${DIG}"
echo "Deploying immutable image: ${IMAGE}"

az containerapp update \
  -n "$APP" -g "$RG" \
  --image "$IMAGE" \
  --set-env-vars "REFRESH_TRIGGER=$(date +%s)" \
  --output none

echo "Live /ops/status:"
curl -sS "$HEALTH_URL"
echo ""
