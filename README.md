# Questionnaire plugin

ELITEA provider plugin that answers questionnaires (Excel, Word, PDF, images) from a project's
knowledge sources with references to the exact page or section. "Not found" is a first-class result.

- `main`: the Pylon plugin (API, UI, worker, `core` domain package).
- `centry`: docker-compose, envs, Pylon configs and the Helm chart (the same split as `inventory_plugin`).

Epic: EliteaAI/elitea_issues#7349. Plan: `handoffs/questionnaire-app/PLAN.md` in the workspace.
