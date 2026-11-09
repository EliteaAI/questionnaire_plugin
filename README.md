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
