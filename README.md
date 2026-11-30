# Questionnaire plugin

ELITEA provider plugin that answers questionnaires (Excel, Word, PDF, images) from a project's
knowledge sources with references to the exact page or section. "Not found" is a first-class result.

- `main`: the Pylon plugin (API, UI, worker, `core` domain package).
- `centry`: docker-compose, envs, Pylon configs and the Helm chart (the same split as `inventory_plugin`).

Epic: EliteaAI/elitea_issues#7349. Plan: `handoffs/questionnaire-app/PLAN.md` in the workspace.

## Testing

```bash
# from pylon_questionnaire/plugins, with the provider venv (providers/questionnaire_plugin/.venv)
PYTHONPATH=.. ../../.venv/bin/python -m pytest questionnaire_plugin/tests -q

# include the integration tests: point them at a throwaway PostgreSQL with pgvector
QUESTIONNAIRE_TEST_DATABASE_URL=postgresql+psycopg://user:pass@127.0.0.1:55432/qtest \
  PYTHONPATH=.. ../../.venv/bin/python -m pytest questionnaire_plugin/tests -q
```

- **Database:** production and the integration tests (`tests/integration/`) run on PostgreSQL with pgvector, the
  only supported database. SQLite is used **only** by the unit-test fixtures in `tests/conftest.py` (a fresh file
  per test, schema from the models); the SQLite type variants and `as_utc` in `core/db/base.py` exist for those
  fixtures and change nothing on PostgreSQL.
- **Platform and model:** unit tests use `core/platform/fake.py` and the scripted model in `tests/fakes.py`; nothing
  calls a real platform. The integration tests start the worker through `tests/integration/fake_worker.py`.

## Worker image (build and push)

`Dockerfile.worker` builds a prebaked, self-contained worker image (digest-pinned `python:3.12.16-slim-trixie` + pinned
`requirements.txt` + plugin code, running as uid `33`). It does not include Pylon, `elitea-sdk`, `torch`, or UI assets.

### Manual CI build and release (`.github/workflows/build-worker.yml`)

- Triggered manually via **Actions → Build Questionnaire Worker Image → Run workflow** (`workflow_dispatch`, no automatic push/PR builds):
  - `version` (optional, `MAJOR.MINOR.PATCH`, e.g. `1.0.2`): publishes `ghcr.io/eliteaai/questionnaire-worker:<version>` alongside `:sha-<short-sha>` from `main` (refuses to overwrite an existing release tag).
  - `push` (boolean, default `true`): pushes to GHCR after the smoke test (only allowed on `main`; uncheck for a dry-run build and smoke test).
- **One-time GHCR setup for Actions push:** Because the package was initially created from a workstation, open
  https://github.com/orgs/EliteaAI/packages/container/questionnaire-worker/settings → **Manage Actions access** →
  **Add Repository** → `EliteaAI/questionnaire_plugin` with **Write** role so `GITHUB_TOKEN` can push. Without this,
  the workflow fails with `denied: permission_denied: read_package`, and you can still build and push manually from a
  workstation with `write:packages` access.

### Naming and versioning

- **Repository:** `ghcr.io/eliteaai/questionnaire-worker` (matches `deepwiki-worker` and `inventory-worker`).
- **Tags:** semantic `MAJOR.MINOR.PATCH` (`1.0.0`, `1.0.1`, …) for releases and `sha-<short-sha>` for CI builds on
  `main`. Bump the patch/minor version on each release; never recycle an existing tag.

### Prerequisites (manual local build/push)

- Default Docker context (not `minikube` — confirm with `docker context show`).
- Registry login with `write:packages` access to `EliteaAI`: `docker login ghcr.io`.
- Clean checkout of the target commit on `main`.

### Build and push (`linux/amd64` production)

Run from the root of the plugin repository (where `Dockerfile.worker` and `requirements.txt` live):

```bash
docker buildx build \
  --platform linux/amd64 \
  -f Dockerfile.worker \
  -t ghcr.io/eliteaai/questionnaire-worker:1.0.3 \
  --push \
  .
```

If testing on Apple Silicon / ARM64 minikube in addition to `amd64`, publish a multi-arch manifest:

```bash
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  -f Dockerfile.worker \
  -t ghcr.io/eliteaai/questionnaire-worker:1.0.3 \
  --push \
  .
```

For local-only Compose development builds (used by `docker-compose.yml` on `centry`):

```bash
docker build -f Dockerfile.worker -t questionnaire-worker:local .
```

### Verify the published image

```bash
docker buildx imagetools inspect ghcr.io/eliteaai/questionnaire-worker:1.0.3
docker run --rm --platform linux/amd64 ghcr.io/eliteaai/questionnaire-worker:1.0.3 \
  python -c "import plugins.questionnaire_plugin.worker.main as m; print(m.__file__)"
```

After publishing a new worker version, update the default tag in the `centry` branch (`docker-compose.prod.yaml`
`QUESTIONNAIRE_WORKER_IMAGE` default and `chart/values.yaml` `worker.image.tag`).

## Provider registration CLI

`GET /descriptor` intentionally redacts `X-Questionnaire-Proxy-Secret` and is guarded like all non-health routes. For
deployments that register from a script (Compose or Kubernetes) rather than storing a long-lived `AI_RUN_PLATFORM_TOKEN`
in the API container, run the one-shot registration module inside the container with a platform admin PAT on stdin:

```bash
# Docker Compose (register globally for project 1)
printf '%s' "$ADMIN_TOKEN" | docker compose exec -T -e PYTHONPATH=/data pylon_questionnaire \
  python3 -m plugins.questionnaire_plugin.register --project-id 1

# Kubernetes
printf '%s' "$ADMIN_TOKEN" | kubectl exec -i deploy/<release>-api -- \
  env PYTHONPATH=/data python3 -m plugins.questionnaire_plugin.register --project-id 1
```

## UI build

`.github/workflows/build-ui.yml` builds `static/ui/dist/` automatically:

- **Push to `main`** (when `static/ui/template/**` or `.github/workflows/build-ui.yml` changes): builds the Vite UI with
  Node 20 (`npm ci && npm run build`) and commits/pushes updated `static/ui/dist/` artifacts to `main` with `[skip ci]`.
- **Pull request to `main`**: validates the UI build and uploads `questionnaire-ui-dist` as a workflow artifact.
- **Manual trigger (`workflow_dispatch`)**: run via **Actions → Build Questionnaire Plugin UI → Run workflow**; when run
  on `main`, commits and pushes `static/ui/dist/`.

For local testing only, build with `cd static/ui && ./build.sh` (or `cd static/ui/template && npm ci && npm run build`).
Do not commit local `static/ui/dist/` changes in feature PRs so CI remains the single source of truth for hashed asset files.
