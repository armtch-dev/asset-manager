#!/usr/bin/env bash
# Local release: test, build the multi-arch image, push to GHCR, tag, publish
# release notes. Replaces the former GitHub Actions pipeline.
#
# Usage:   ./scripts/release.sh            (releases the version in ./VERSION)
# Needs:   Docker Desktop running; gh CLI authenticated with write:packages
#          (grant once with: gh auth refresh -h github.com -s write:packages)
set -euo pipefail
cd "$(dirname "$0")/.."

IMAGE="ghcr.io/armtch-dev/asset-manager"
VERSION="$(tr -d '[:space:]' < VERSION)"
MAJOR_MINOR="${VERSION%.*}"

[[ -n "$VERSION" ]] || { echo "VERSION file is empty" >&2; exit 1; }

if git rev-parse "v${VERSION}" >/dev/null 2>&1; then
  echo "Tag v${VERSION} already exists — bump VERSION first." >&2
  exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Working tree is dirty — commit or stash before releasing." >&2
  exit 1
fi

echo "==> Lint + tests"
.venv/bin/ruff check app tests
.venv/bin/python -m pytest -q

echo "==> Docker login (via gh token)"
if ! gh auth status 2>&1 | grep -q "write:packages"; then
  echo "gh token lacks write:packages. Run:" >&2
  echo "  gh auth refresh -h github.com -s write:packages" >&2
  exit 1
fi
gh auth token | docker login ghcr.io -u "$(gh api user --jq .login)" --password-stdin

echo "==> Build + push ${IMAGE}:${VERSION} (linux/amd64, linux/arm64)"
docker buildx inspect asset-manager-builder >/dev/null 2>&1 \
  || docker buildx create --name asset-manager-builder --driver docker-container
docker buildx build \
  --builder asset-manager-builder \
  --platform linux/amd64,linux/arm64 \
  --tag "${IMAGE}:${VERSION}" \
  --tag "${IMAGE}:${MAJOR_MINOR}" \
  --tag "${IMAGE}:latest" \
  --push \
  .

echo "==> Git tag + GitHub release"
git tag -a "v${VERSION}" -m "Release v${VERSION}"
git push origin "v${VERSION}"
gh release create "v${VERSION}" --title "v${VERSION}" --generate-notes

echo "==> Released v${VERSION}"
