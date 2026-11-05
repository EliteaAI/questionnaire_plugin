# questionnaire-plugin Helm chart

Deploys the ELITEA Questionnaire provider as two Deployments:

- `api`: Pylon pod (image `ghcr.io/eliteaai/pylon`) that bootstraps the plugin and serves the API/UI.
- `worker`: run executor (image `ghcr.io/eliteaai/questionnaire-worker`).

There is no PVC (PostgreSQL and the platform artifact store hold all state;
`/data` is an `emptyDir`), no ingress, no K8s Jobs and no RBAC. The Service is
ClusterIP and cluster-internal only; users reach it through the platform's
`ui_host` proxy.

## Prerequisites

- A PostgreSQL database for the plugin (SQLAlchemy URL).
- The platform's Redis (RPC bus) and its RPC HMAC key.
- A registration token for the platform descriptor endpoint.

## Secrets

Create a Secret with these keys (placeholders below, never commit real values):

```bash
kubectl create secret generic questionnaire-secrets \
  --namespace <ns> \
  --from-literal=database-url='postgresql+psycopg://<user>:<password>@<host>:5432/questionnaire' \
  --from-literal=ui-host-shared-secret='<random-32-byte-urlsafe>' \
  --from-literal=credential-key='<fernet-key>' \
  --from-literal=ai-run-platform-token='<platform-token>' \
  --from-literal=redis-password='<redis-password>' \
  --from-literal=rpc-hmac-key='<platform-rpc-hmac-key>' \
  --from-literal=license-password=''
```

Generate values with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"                      # ui-host-shared-secret
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"  # credential-key
```

Required for a working install: `database-url`, `ui-host-shared-secret`,
`credential-key`. The others are optional in the pod spec.
Alternatively set the `secrets.*` values inline and the chart creates the Secret
(not recommended outside tests).

## Install

```bash
helm install questionnaire chart/ \
  --namespace <ns> \
  --set secrets.existingSecret=questionnaire-secrets \
  --set config.platformApiUrl=http://<pylon-main>:8080 \
  --set config.aiRunPlatformUrl=http://<pylon-main>:8080/api/v2/elitea_core/register_descriptor/administration/1 \
  --set redis.host=<redis-host> \
  --set redis.namePrefix=<platform-name-prefix>
```

`config.serviceLocationUrl` defaults to
`http://<fullname>.<namespace>.svc.cluster.local:8080`.

## Verify

```bash
helm lint chart/
helm template test chart/ --set secrets.databaseUrl=x --set secrets.uiHostSharedSecret=y > /dev/null
```
