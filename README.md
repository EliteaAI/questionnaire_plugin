# Questionnaire provider: deployment (centry branch)

docker-compose stack, env files, Pylon configuration and the Helm chart for the ELITEA Questionnaire
provider. The plugin code lives on the `main` branch of this repository and is checked out at
`pylon_questionnaire/plugins/questionnaire_plugin/` (git-ignored here), the same split as `inventory_plugin`.

## Deploy to an environment

This section deploys the app with Docker Compose, next to a platform that runs with Compose on the same host.
The Helm chart in `chart/` is a separate way and is not described here.

### What runs

| Service | Purpose |
|---|---|
| `pylon_questionnaire` | API and UI (Pylon). Applies the database migrations at start. |
| `questionnaire_worker` | Runs the questionnaire runs. Built from the plugin code. |
| `questionnaire_db` | PostgreSQL with pgvector. Skip it only if you use your own database server (see below). |
| `questionnaire_ui_build` | One-shot job that builds the UI bundle. Runs only with the profile `ui-build`. |

No service publishes a host port. The platform reaches the app through its `ui_host` proxy, over the Docker network.

### Prerequisites

- Docker with the Compose plugin, on the host that runs the platform.
- The platform is running. Its Docker network is `centry_centry`. If it has another name, set `PLATFORM_NETWORK`
  in the shell or in a file `.env` next to `docker-compose.yml`. Compose does not read it from `envs/*.env`.
- An admin token of the platform and the ID of the project in which the app is registered.
- The Redis password and the RPC HMAC key of the platform (the same values as in the platform env files).
- The license user and password that the platform uses to fetch plugins from GitHub.
- Read access to `https://github.com/EliteaAI/questionnaire_plugin` (a private repository).
- Internet access to pull images and npm packages.

### Steps

1. Clone the `centry` branch and enter the folder:
   ```
   git clone -b centry https://github.com/EliteaAI/questionnaire_plugin.git questionnaire_plugin_deploy
   cd questionnaire_plugin_deploy
   ```
2. Check out the plugin code from `main`. The worker image and the UI build need it, and the API and the worker
   then run the same commit:
   ```
   git clone -b main https://github.com/EliteaAI/questionnaire_plugin.git pylon_questionnaire/plugins/questionnaire_plugin
   ```
3. Create the env files, fill every empty secret and replace every `<placeholder>` (see the variable table below):
   ```
   cp envs/override.env.example envs/override.env
   cp envs/db.env.example envs/db.env
   ```
   The example files leave every secret empty on purpose, with a comment above it that says how to make the value.
   A secret that you forget makes the app refuse to start (or the database refuse to initialise), and no public
   placeholder can run by mistake. The URL `QUESTIONNAIRE_DATABASE_URL` holds the text `<db-password>`: replace it.
   The password in `envs/db.env` (`POSTGRES_PASSWORD`) and the password in `QUESTIONNAIRE_DATABASE_URL` must be the same.
   If the password has special characters, URL-encode it in the URL.

   PostgreSQL applies `POSTGRES_PASSWORD` only when the volume `questionnaire_pgdata` is first created. To change the
   password later, run `ALTER ROLE` in the database, or remove and create the volume again (this deletes the data).

   The bundled database joins the platform network, so other containers on that network can reach its port 5432
   (the password protects it). To avoid this, put `questionnaire_db` on a private network that only
   `pylon_questionnaire` and `questionnaire_worker` also join.
4. Give the Pylon user (`33:33`) write access to the data folder:
   ```
   sudo chown -R 33:33 pylon_questionnaire
   ```
5. Build the UI bundle. The plugin repository has no pipeline that builds it, so do this on the host:
   ```
   docker compose --profile ui-build run --rm questionnaire_ui_build
   ```
   The build job runs as user `33:33` too, so the folder must belong to `33:33` (step 4). Otherwise `npm ci` fails with
   `EACCES`. The build in the update step runs as the same user.

   The result is `pylon_questionnaire/plugins/questionnaire_plugin/static/ui/dist`. Without it the UI page answers 404.
6. Start the app:
   ```
   docker compose up -d --build
   ```
   The first start of `pylon_questionnaire` installs the plugin requirements and takes about 20 minutes. The worker
   waits for the database migrations during this time.

### Variables

Set the variables in `envs/override.env`. Variables with a default live in `envs/default.env`; change them only when needed.
A variable that `override.env` sets with an empty value replaces the default, so leave it out.

| Name | Required | Default | Secret |
|---|---|---|---|
| `APP_URL` | yes | `http://pylon_questionnaire:8080` | no |
| `PLATFORM_API_URL` | yes | `http://pylon_main:8080` | no |
| `AI_RUN_PLATFORM_URL` | yes | empty (no registration) | no |
| `AI_RUN_PLATFORM_TOKEN` | yes | empty | yes |
| `QUESTIONNAIRE_DATABASE_URL` | yes | empty (the app does not start) | yes |
| `UI_HOST_SHARED_SECRET` | yes, 16 characters or more | empty (the app does not start) | yes |
| `QUESTIONNAIRE_CREDENTIAL_KEY` | yes | empty | yes |
| `REDIS_PASSWORD` | yes | empty | yes |
| `RPC_HMAC_KEY` | yes | empty | yes |
| `LICENSE_USERNAME` | yes | empty | no |
| `LICENSE_PASSWORD` | yes | empty | yes |
| `REDIS_HOST`, `REDIS_PORT`, `REDIS_SSL` | no | `redis`, `6379`, `false` | no |
| `NAME_PREFIX` | no | `centry` | no |
| `ELITEA_RELEASE` | no | `main` | no |
| `QUESTIONNAIRE_PLATFORM_TLS_VERIFY` | no | `true` | no |
| `QUESTIONNAIRE_WORKER_MAX_RUNS` | no | `2` | no |
| `QUESTIONNAIRE_INSTALLATION_MAX_RUNS` | no | `4` | no |
| `QUESTIONNAIRE_LEASE_SECONDS` | no | `60` | no |
| `QUESTIONNAIRE_HEARTBEAT_SECONDS` | no | `20` (must be below the lease) | no |
| `QUESTIONNAIRE_POLL_SECONDS` | no | `2` | no |
| `QUESTIONNAIRE_ROLES_CACHE_SECONDS` | no | `300` | no |
| `QUESTIONNAIRE_STAGE_SET` | no | `m1` | no |
| `QUESTIONNAIRE_LOG_LEVEL` | no | `INFO` | no |
| `QUESTIONNAIRE_SCHEMA_WAIT_SECONDS` | no | `1800` | no |
| `QUESTIONNAIRE_SHUTDOWN_GRACE_SECONDS` | no | `30` | no |
| `PYLON_IMAGE` (shell or `.env`) | no | `ghcr.io/eliteaai/pylon:1.2.31` | no |
| `PLATFORM_NETWORK` (shell or `.env`) | no | `centry_centry` | no |

Two processes read these variables. The API (`pylon_questionnaire`) reads the keys that
`pylon_questionnaire/configs/questionnaire_plugin.yml` maps from them. The worker (`questionnaire_worker`) reads
the environment directly. These variables are read by the worker only; the API ignores them, so they are not mapped in the YAML:
`QUESTIONNAIRE_WORKER_MAX_RUNS`, `QUESTIONNAIRE_POLL_SECONDS`, `QUESTIONNAIRE_STAGE_SET`, `QUESTIONNAIRE_LOG_LEVEL`,
`QUESTIONNAIRE_SCHEMA_WAIT_SECONDS`, `QUESTIONNAIRE_SHUTDOWN_GRACE_SECONDS`. The API log level comes from `log.level` in `pylon.yml`.

Generate the secrets with (the example files repeat these commands):

```
python3 -c "import secrets; print(secrets.token_urlsafe(32))"                                  # UI_HOST_SHARED_SECRET
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"     # QUESTIONNAIRE_CREDENTIAL_KEY
```

`AI_RUN_PLATFORM_URL` has the form `http://pylon_main:8080/api/v2/elitea_core/register_descriptor/<project_id>`.

### Use your own database server

1. Create an empty database and a role for the app. The server needs the `pgvector` extension available.
2. Set `QUESTIONNAIRE_DATABASE_URL` in `envs/override.env` to its URL.
3. Start without the bundled database:
   ```
   docker compose up -d --build --no-deps pylon_questionnaire questionnaire_worker
   ```
   Still create `envs/db.env` as in step 3 of the deploy steps: Compose checks every env file, also of services that it does not start.

### Check the deployment

1. `docker compose ps` shows `questionnaire_db` and `pylon_questionnaire` as `healthy`. The health check of
   `pylon_questionnaire` calls the same `/health` route as step 2 and passes only with `UP` and `at_head`.
2. The health route answers `UP` and `at_head`. It needs no secret:
   ```
   docker compose exec pylon_questionnaire python3 -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8080/health', timeout=5).read().decode())"
   ```
   The fields `status` (`UP`) and `database` (`at_head`) matter. `database` is `migrating` while the migrations run.
3. The log has the line `Questionnaire Plugin core ready`:
   ```
   docker compose logs pylon_questionnaire | grep "Questionnaire Plugin core ready"
   ```
4. In the platform provider list, the provider `questionnaire` is `healthy`.
5. The app page opens in the platform UI (`/app/ui_host/questionnaire/ui/<project_id>/`) and answers 200.

### Update

1. `sudo -u '#33' git -C pylon_questionnaire/plugins/questionnaire_plugin pull`
   The folder belongs to uid 33 (step 4), and Git refuses to work in a folder of another user.
2. Build the UI bundle again (step 5) and start with `docker compose up -d --build`.
3. `docker compose restart pylon_questionnaire`. The API does not reload the plugin code by itself.

### Turn the app off and on

- Off: `docker compose down`. The database volume `questionnaire_pgdata` stays. Then remove the registration row so that the
  provider list shows no stale entry (use the same token and project as in `AI_RUN_PLATFORM_URL`):
  ```
  curl -X DELETE -H "Authorization: Bearer <platform-admin-token>" \
    "http://<platform-host>/api/v2/elitea_core/register_descriptor/<project_id>?provider_name=questionnaire&service_location_url=http://pylon_questionnaire:8080"
  ```
- On: `docker compose up -d`. The app registers itself again at start.
- To delete the data too, add `-v` to `down`. This removes the database.

### Debug with a host port

The app publishes no port. For a short check from the host, add `docker-compose.override.yml` next to the compose file:

```
services:
  pylon_questionnaire:
    ports:
      - "127.0.0.1:8080:8080"
```

Remove the file after the check. Do not expose the port on a public interface: the app trusts the headers that `ui_host` sets.
