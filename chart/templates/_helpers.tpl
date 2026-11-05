{{- define "questionnaire.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "questionnaire.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "questionnaire.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "questionnaire.labels" -}}
helm.sh/chart: {{ include "questionnaire.chart" . }}
{{ include "questionnaire.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/* Selector labels */}}
{{- define "questionnaire.selectorLabels" -}}
app.kubernetes.io/name: {{ include "questionnaire.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "questionnaire.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "questionnaire.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "questionnaire.serviceLocationUrl" -}}
{{- if .Values.config.serviceLocationUrl }}
{{- .Values.config.serviceLocationUrl }}
{{- else }}
{{- printf "http://%s.%s.svc.cluster.local:%d" (include "questionnaire.fullname" .) .Release.Namespace (int .Values.service.port) }}
{{- end }}
{{- end }}

{{/* Name of the Secret holding credentials */}}
{{- define "questionnaire.secretName" -}}
{{- if .Values.secrets.existingSecret }}
{{- .Values.secrets.existingSecret }}
{{- else }}
{{- printf "%s-secrets" (include "questionnaire.fullname" .) }}
{{- end }}
{{- end }}

{{/* secretKeyRef env entry: dict "name" ENV_NAME "key" secret-key "ctx" . "optional" bool */}}
{{- define "questionnaire.secretEnv" -}}
- name: {{ .name }}
  valueFrom:
    secretKeyRef:
      name: {{ include "questionnaire.secretName" .ctx }}
      key: {{ .key }}
      {{- if .optional }}
      optional: true
      {{- end }}
{{- end }}
