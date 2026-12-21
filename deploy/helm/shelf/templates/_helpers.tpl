{{/* Expand the name of the chart. */}}
{{- define "shelf.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Fully qualified app name. */}}
{{- define "shelf.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Common labels. */}}
{{- define "shelf.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "shelf.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Selector labels. */}}
{{- define "shelf.selectorLabels" -}}
app.kubernetes.io/name: {{ include "shelf.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* Reusable env block: envFrom (secret) + SHELF_DEV_LOGIN_ENABLED +
.Values.nats.url + .Values.extraEnv. The nats.url value flows in through `env` so it's
visible without a Secret round-trip; secrets remain reserved for
credentials. */}}
{{/*
Environment for a shelf container. Called with a dict:
  include "shelf.containerEnv" (dict "root" . "component" "api")
`component` decides what only one kind of pod gets: the issue-reporting
token goes to the API alone — workers queue failures without it, and
nothing else needs a key to the issue tracker.
*/}}
{{- define "shelf.containerEnv" -}}
{{- $root := .root -}}
{{- $v := $root.Values -}}
{{- $ir := $v.issueReporting | default dict -}}
{{- $irToken := and (eq .component "api") ($ir.tokenSecret | default dict).name -}}
{{- $irHosts := and (eq .component "api") $ir.allowedHosts -}}
{{- if $v.existingSecretName }}
envFrom:
  - secretRef:
      name: {{ $v.existingSecretName }}
{{- end }}
{{- /* SHELF_DEV_LOGIN_ENABLED is always set, so a value left in
existingSecretName cannot turn it on: env wins over envFrom. The API
refuses to start with it on unless SHELF_PUBLIC_BASE_URL is localhost. */}}
env:
  - name: SHELF_DEV_LOGIN_ENABLED
    value: {{ if eq (toString (($v.devLogin | default dict).enabled)) "true" }}"true"{{ else }}"false"{{ end }}
{{- if $v.nats.url }}
  - name: SHELF_NATS_URL
    value: {{ $v.nats.url | quote }}
{{- end }}
{{- if $v.gotenberg.enabled }}
  - name: SHELF_GOTENBERG_URL
    value: "http://{{ include "shelf.fullname" $root }}-gotenberg:3000"
{{- end }}
{{- if $v.frameAncestors }}
  - name: SHELF_FRAME_ANCESTORS
    value: {{ if kindIs "string" $v.frameAncestors }}{{ $v.frameAncestors | quote }}{{ else }}{{ $v.frameAncestors | toJson | quote }}{{ end }}
{{- end }}
{{- if $irToken }}
  - name: SHELF_ISSUE_REPORT_TOKEN
    valueFrom:
      secretKeyRef:
        name: {{ $ir.tokenSecret.name }}
        key: {{ $ir.tokenSecret.key | default "token" }}
{{- end }}
{{- if $irHosts }}
  - name: SHELF_ISSUE_REPORT_ALLOWED_HOSTS
    value: {{ $ir.allowedHosts | toJson | quote }}
{{- end }}
{{- with $v.extraEnv }}
{{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
