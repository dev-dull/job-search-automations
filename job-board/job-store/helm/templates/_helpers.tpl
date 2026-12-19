{{/* Chart name, overridable via nameOverride. */}}
{{- define "job-store.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Fully-qualified app name: <release>-<chart>, deduped and clamped to 63 chars. */}}
{{- define "job-store.fullname" -}}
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

{{- define "job-store.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "job-store.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "job-store.selectorLabels" -}}
app.kubernetes.io/name: {{ include "job-store.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* Secret name: the externally-managed Secret if given, else the chart's own. */}}
{{- define "job-store.secretName" -}}
{{- if .Values.secret.existingSecret -}}
{{- .Values.secret.existingSecret -}}
{{- else -}}
{{- printf "%s-secret" (include "job-store.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* ---- MCP server (#85) ------------------------------------------------- */}}

{{/* <fullname>-mcp, clamped to 63 chars. */}}
{{- define "job-store.mcp.fullname" -}}
{{- printf "%s-mcp" (include "job-store.fullname" . | trunc 59 | trimSuffix "-") -}}
{{- end -}}

{{/* A different app name from the job-store's, so the job-store Service (which
     selects on name+instance) never routes inbox traffic to MCP pods. */}}
{{- define "job-store.mcp.selectorLabels" -}}
app.kubernetes.io/name: {{ printf "%s-mcp" (include "job-store.name" . | trunc 59 | trimSuffix "-") }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "job-store.mcp.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "job-store.mcp.selectorLabels" . }}
app.kubernetes.io/component: mcp
app.kubernetes.io/part-of: {{ include "job-store.name" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "job-store.mcp.secretName" -}}
{{- if .Values.mcp.existingSecret -}}
{{- .Values.mcp.existingSecret -}}
{{- else -}}
{{- printf "%s-secret" (include "job-store.mcp.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* The job-store's in-cluster URL unless mcp.jobStoreUrl overrides it. */}}
{{- define "job-store.mcp.jobStoreUrl" -}}
{{- if .Values.mcp.jobStoreUrl -}}
{{- .Values.mcp.jobStoreUrl -}}
{{- else -}}
{{- printf "http://%s.%s.svc:%v" (include "job-store.fullname" .) .Release.Namespace .Values.service.port -}}
{{- end -}}
{{- end -}}

{{/* Host header values the MCP server accepts: its Service names, the MCP
     ingress hosts, and anything in mcp.allowedHosts. */}}
{{- define "job-store.mcp.allowedHosts" -}}
{{- $name := include "job-store.mcp.fullname" . -}}
{{- $ns := .Release.Namespace -}}
{{- $hosts := list -}}
{{- range (list $name (printf "%s.%s" $name $ns) (printf "%s.%s.svc" $name $ns) (printf "%s.%s.svc.cluster.local" $name $ns)) -}}
{{- /* Bare too: a client on port 80 sends Host without a port. */ -}}
{{- $hosts = append $hosts . -}}
{{- $hosts = append $hosts (printf "%s:*" .) -}}
{{- end -}}
{{- if .Values.mcp.ingress.enabled -}}
{{- range .Values.mcp.ingress.hosts -}}
{{- $hosts = append $hosts .host -}}
{{- $hosts = append $hosts (printf "%s:*" .host) -}}
{{- end -}}
{{- end -}}
{{- range .Values.mcp.allowedHosts -}}
{{- $hosts = append $hosts . -}}
{{- end -}}
{{- join "," $hosts -}}
{{- end -}}

{{/* Fail the render if a long nameOverride/fullnameOverride makes the MCP
     names collide with the job-store's after truncation: identical selectors
     would let each Service route to the other's pods, sending inbox traffic
     to the MCP server or MCP traffic to the unauthenticated job-store. */}}
{{- define "job-store.mcp.validate" -}}
{{- if eq (include "job-store.mcp.fullname" .) (include "job-store.fullname" .) -}}
{{- fail "mcp: the MCP resource name equals the job-store's after truncation; shorten fullnameOverride/nameOverride" -}}
{{- end -}}
{{- $mcpName := get (include "job-store.mcp.selectorLabels" . | fromYaml) "app.kubernetes.io/name" -}}
{{- if eq $mcpName (include "job-store.name" .) -}}
{{- fail "mcp: the MCP app name equals the job-store's after truncation; shorten nameOverride" -}}
{{- end -}}
{{- end -}}
