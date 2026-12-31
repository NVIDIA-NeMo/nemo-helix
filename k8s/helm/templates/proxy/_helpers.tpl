{{/*
SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}

{{/*
Create a named Envoy service name which can be included from parent chart
*/}}
{{- define "nhx-envoy.servicename" }}
{{- printf "%s-envoy" ( include "nemo-helix.fullname" . | trunc 57 ) }}
{{- end }}

{{/*
Dedicated ClusterIP Service name for Envoy's read-only metrics listener.
*/}}
{{- define "nhx-envoy.metricsServicename" -}}
{{- include "nemo-helix.suffixedName" (dict "root" . "suffix" "-envoy-metrics") -}}
{{- end -}}

{{/* A ConfigMap name may be a DNS subdomain: keep the full release-specific
name and put the digest in its own label. */}}
{{- define "nhx-envoy.bootstrapName" -}}
{{- printf "%s.%s" (include "nhx-envoy.servicename" .) (include "nhx-envoy.bootstrapData" . | sha256sum | trunc 16) -}}
{{- end -}}

{{/* Kubelet cannot HTTP GET a pod's loopback. Adapt only the stock handler,
preserving probe timing and custom handlers, including on --reuse-values upgrades. */}}
{{- define "nhx-envoy.adminProbe" -}}
{{- $probe := deepCopy .probe -}}
{{- $http := $probe.httpGet | default dict -}}
{{- if and .local $http (empty $http.host) (has (toString $http.port) (list "admin" (toString .port))) -}}
{{- if not (and (eq $http.path "/ready") (eq ($http.scheme | default "HTTP") "HTTP") (empty $http.httpHeaders)) -}}
{{- fail "The stock Envoy admin listener is loopback-only. Replace the custom Pod-IP admin HTTP probe with a container-local exec probe (or use the stock /ready handler)." -}}
{{- end -}}
{{- $_ := unset $probe "httpGet" -}}
{{- $check := `exec 3<>/dev/tcp/localhost/"$1"
printf 'GET /ready HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n' >&3
read -r proto code rest <&3
test "$code" = 200` -}}
{{- $_ := set $probe "exec" (dict "command" (list "/bin/bash" "-ec" $check "--" (toString .port))) -}}
{{- end -}}
{{- toYaml $probe -}}
{{- end -}}

{{/*
Create the Envoy image reference.
*/}}
{{- define "nhx-envoy.image" -}}
{{- if .Values.envoyProxy.image.digest -}}
{{ printf "%s@%s" .Values.envoyProxy.image.repository .Values.envoyProxy.image.digest }}
{{- else -}}
{{ printf "%s:%s" .Values.envoyProxy.image.repository .Values.envoyProxy.image.tag }}
{{- end -}}
{{- end }}

{{/*
Labels for Envoy proxy resources (component + platform labels).
*/}}
{{- define "nhx-envoy.labels" -}}
app.kubernetes.io/component: nhx-envoy
{{ include "nemo-helix.labels" . }}
{{- end }}

{{/*
Create the name of the Envoy service account to use
*/}}
{{- define "nhx-envoy.serviceAccountName" -}}
{{- if .Values.envoyProxy.serviceAccount.create }}
{{- default (printf "%s-envoy" (include "nemo-helix.fullname" .)) .Values.envoyProxy.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.envoyProxy.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Whether the dedicated read-only Envoy metrics listener is enabled.
Auto-enables when envoyProxy.serviceMonitor.enabled is true for the stock bootstrap
unless explicitly overridden. Custom configOverride bootstraps must opt in with
envoyProxy.metrics.enabled=true (providing their own listener on envoyProxy.metrics.port).
*/}}
{{- define "nhx-envoy.metricsEnabled" -}}
{{- $metrics := .Values.envoyProxy.metrics | default dict -}}
{{- $serviceMonitor := .Values.envoyProxy.serviceMonitor | default dict -}}
{{- if kindIs "bool" $metrics.enabled -}}
{{- if $metrics.enabled -}}true{{- end -}}
{{- else if and $serviceMonitor.enabled (not .Values.envoyProxy.configOverride) -}}
true
{{- end -}}
{{- end -}}

{{/*
Port for the dedicated read-only Envoy metrics listener.
*/}}
{{- define "nhx-envoy.metricsPort" -}}
{{- $metrics := .Values.envoyProxy.metrics | default dict -}}
{{- default 9902 $metrics.port -}}
{{- end -}}

{{/*
Service port name targeted by envoy-servicemonitor.yaml.
Uses the dedicated read-only metrics port when active, or falls back to admin for
custom configOverride bootstraps with envoyProxy.service.exposeAdminPort=true.
*/}}
{{- define "nhx-envoy.serviceMonitorPortName" -}}
{{- if include "nhx-envoy.metricsEnabled" . -}}
metrics
{{- else -}}
admin
{{- end -}}
{{- end -}}

{{/*
TCP port number corresponding to the active Envoy metrics scrape target.
*/}}
{{- define "nhx-envoy.serviceMonitorPortNumber" -}}
{{- if include "nhx-envoy.metricsEnabled" . -}}
{{ include "nhx-envoy.metricsPort" . }}
{{- else -}}
{{ .Values.envoyProxy.adminPort }}
{{- end -}}
{{- end -}}

{{/*
Validate Envoy dedicated read-only metrics listener and ServiceMonitor settings.
*/}}
{{- define "nhx-envoy.validateMetricsConfig" -}}
{{- if and (include "nemo-helix.authEnabled" .) .Values.envoyProxy.enabled -}}
{{- $metrics := .Values.envoyProxy.metrics | default dict -}}
{{- $serviceMonitor := .Values.envoyProxy.serviceMonitor | default dict -}}
{{- if .Values.envoyProxy.configOverride -}}
{{- if and $serviceMonitor.enabled (not (or (include "nhx-envoy.metricsEnabled" .) .Values.envoyProxy.service.exposeAdminPort)) -}}
{{- fail "envoyProxy.serviceMonitor.enabled with envoyProxy.configOverride requires either a metrics listener on envoyProxy.metrics.port with envoyProxy.metrics.enabled=true, or envoyProxy.service.exposeAdminPort=true to scrape the admin port" -}}
{{- end -}}
{{- else -}}
{{- if and $serviceMonitor.enabled (kindIs "bool" $metrics.enabled) (not $metrics.enabled) -}}
{{- fail "envoyProxy.serviceMonitor.enabled requires envoyProxy.metrics.enabled not to be false (ServiceMonitor scrapes the dedicated read-only metrics port)" -}}
{{- end -}}
{{- end -}}
{{- if include "nhx-envoy.metricsEnabled" . -}}
{{- $metricsPort := include "nhx-envoy.metricsPort" . | int -}}
{{- $servicePort := .Values.envoyProxy.service.port | int -}}
{{- $adminPort := .Values.envoyProxy.adminPort | int -}}
{{- if or (le $metricsPort 0) (gt $metricsPort 65535) -}}
{{- fail (printf "envoyProxy.metrics.port (%d) must be a valid TCP port (1-65535)" $metricsPort) -}}
{{- end -}}
{{- if eq $metricsPort $servicePort -}}
{{- fail (printf "envoyProxy.metrics.port (%d) must differ from envoyProxy.service.port (%d)" $metricsPort $servicePort) -}}
{{- end -}}
{{- if eq $metricsPort $adminPort -}}
{{- fail (printf "envoyProxy.metrics.port (%d) must differ from envoyProxy.adminPort (%d)" $metricsPort $adminPort) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Whether any enabled chart-managed route (Ingress, HTTPRoute, or OpenShift Route)
resolves a backend Service matching the chart's Envoy Service name.
*/}}
{{- define "nhx-envoy.routeTargetsEnvoy" -}}
{{- $envoyService := include "nhx-envoy.servicename" . | trim -}}
{{- $targetsEnvoy := false -}}
{{- $ingress := .Values.ingress | default dict -}}
{{- if $ingress.enabled -}}
{{- $hosts := $ingress.hosts | default list -}}
{{- if $ingress.defaultHost -}}
{{- if gt (len $hosts) 0 -}}
{{- range ((index $hosts 0).paths | default list) -}}
{{- if and .service (eq (tpl (.service | toString) $ | trim) $envoyService) -}}
{{- $targetsEnvoy = true -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else -}}
{{- range $hosts -}}
{{- range (.paths | default list) -}}
{{- if and .service (eq (tpl (.service | toString) $ | trim) $envoyService) -}}
{{- $targetsEnvoy = true -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $httpRoute := .Values.httpRoute | default dict -}}
{{- if and (not $targetsEnvoy) $httpRoute.enabled -}}
{{- range ($httpRoute.pathRules | default list) -}}
{{- range (.backends | default list) -}}
{{- if and .service (eq (tpl (.service | toString) $ | trim) $envoyService) -}}
{{- $targetsEnvoy = true -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $openshiftRoute := .Values.openshiftRoute | default dict -}}
{{- if and (not $targetsEnvoy) $openshiftRoute.enabled $openshiftRoute.service -}}
{{- if eq (tpl ($openshiftRoute.service | toString) $ | trim) $envoyService -}}
{{- $targetsEnvoy = true -}}
{{- end -}}
{{- end -}}
{{- if $targetsEnvoy -}}true{{- end -}}
{{- end -}}
