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
