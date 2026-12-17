#!/usr/bin/env bash
# The same source checks run before PR merge, package publishing and image publishing.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

python scripts/bump-version.py --check
python scripts/generate-cli-reference.py --check
python -m ruff check luma tests scripts observe
bash scripts/validate-stacks.sh
# Keep canonical contract copies in sync across control and observe.
python scripts/sync-contracts.py --check
# Server and package tests serve these generated assets on a clean checkout.
npm run typecheck:dashboard
npm run build:dashboard
python -m unittest discover -s tests -p 'test_*.py'
# Vendored Phosphor icons must match the generator's mapping.
node scripts/generate-dashboard-icons.mjs --check
node --experimental-strip-types --test tests/dashboard/*.test.mjs
node --test dashboard-src/tests/*.cjs
git diff --check
