# Questionnaire provider: deployment (centry branch)

docker-compose stack, env files, Pylon configuration and the Helm chart for the ELITEA Questionnaire
provider. The plugin code lives on the `main` branch of this repository and is checked out at
`pylon_questionnaire/plugins/questionnaire_plugin/` (git-ignored here), the same split as `inventory_plugin`.

Quick start: copy `envs/override.env.example` to `envs/override.env`, fill it in, then
`docker compose up -d --build` next to a running platform (`PLATFORM_NETWORK` defaults to `centry_centry`).
