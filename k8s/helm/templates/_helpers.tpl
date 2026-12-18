{{/*
SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}

{{/*
Expand the name of the chart.
*/}}
{{- define "nemo-helix.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "nemo-helix.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "nemo-helix.labels" -}}
helm.sh/chart: {{ include "nemo-helix.chart" . }}
{{ include "nemo-helix.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "nemo-helix.selectorLabels" -}}
app.kubernetes.io/name: {{ include "nemo-helix.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Merge the base platform config, chart executors, and platformConfig overrides before
chart-managed token signing wiring.
*/}}
{{- define "nemo-helix.mergedConfig" -}}
{{- $platformConfig := default (dict) .Values.platformConfig -}}
{{- $config := mergeOverwrite (include "nemo-helix.unstructuredConfig" . | fromYaml) (include "nemo-helix.builder.platformConfig" . | fromYaml) (deepCopy $platformConfig) -}}
{{- if and (kindIs "map" $config.models) (hasKey $config.models "huggingface_model_puller") -}}
{{- fail "models.huggingface_model_puller was removed. Delete it to use the platform's nhx-api image." -}}
{{- end -}}
{{- $chartExecutors := include "nemo-helix.chartExecutors" . | fromYamlArray -}}
{{- if $chartExecutors }}
{{- $jobs := default (dict) $config.jobs -}}
{{- $merge := dict "items" (default (list) $jobs.executors) "extra" $chartExecutors "keys" (list "provider" "profile") -}}
{{- $_ := set $jobs "executors" (include "nemo-helix.appendMissing" $merge | fromYamlArray) -}}
{{- $_ := set $config "jobs" $jobs -}}
{{- end -}}
{{- with .Values.evals.gymProfile }}{{ if .enabled }}
{{- /* Copied from executor_defaults: a profile the config adds doesn't inherit them. */ -}}
{{- $gymConfig := deepCopy (dig "jobs" "executor_defaults" "kubernetes_job" dict $config) -}}
{{- $_ := set $gymConfig "resources" (deepCopy .resources) -}}
{{- $gym := dict "provider" "cpu" "profile" "gym" "backend" "kubernetes_job" "config" $gymConfig -}}
{{- $jobs := default (dict) $config.jobs -}}
{{- $merge := dict "items" (default (list) $jobs.executors) "extra" (list $gym) "keys" (list "provider" "profile") -}}
{{- $_ := set $jobs "executors" (include "nemo-helix.appendMissing" $merge | fromYamlArray) -}}
{{- $_ := set $config "jobs" $jobs -}}
{{- end }}{{ end -}}
{{- $deploymentExecutors := include "nemo-helix.openshell.deploymentExecutors" . | fromYamlArray -}}
{{- if $deploymentExecutors }}
{{- $deployments := default (dict) $config.deployments -}}
{{- $merge := dict "items" (default (list) $deployments.executors) "extra" $deploymentExecutors "keys" (list "name") -}}
{{- $_ := set $deployments "executors" (include "nemo-helix.appendMissing" $merge | fromYamlArray) -}}
{{- $_ := set $config "deployments" $deployments -}}
{{- end -}}
{{- $auth := default (dict) $config.auth -}}
{{- if include "nemo-helix.sessionEncryptionSecretName" . -}}
{{- $env := "NHX_AUTH_SESSION_ENCRYPTION_KEY" -}}
{{- $oidc := default (dict) $auth.oidc -}}
{{- $sessions := default (dict) $oidc.server_sessions -}}
{{- if and $sessions.encryption_key_env_var (ne $sessions.encryption_key_env_var $env) -}}
{{- fail "auth.oidc.server_sessions.encryption_key_env_var conflicts with secrets.sessionEncryptionKey" -}}
{{- end -}}
{{- range $vars := list .Values.env .Values.api.env -}}
{{- range $k, $v := $vars -}}
{{- if or (eq (toString $k) $env) (and (kindIs "slice" $vars) (eq $v.name $env)) -}}
{{- fail "remove the manual NHX_AUTH_SESSION_ENCRYPTION_KEY env entry before using secrets.sessionEncryptionKey" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $_ := set $sessions "encryption_key_env_var" $env -}}
{{- $_ := set $oidc "server_sessions" $sessions -}}
{{- $_ := set $auth "oidc" $oidc -}}
{{- $_ := set $config "auth" $auth -}}
{{- end -}}
{{- /* Each role supplied in platformConfig replaces that role's entire base definition. */ -}}
{{- $roleOverrides := get (default (dict) $platformConfig.auth) "roles" -}}
{{- if kindIs "map" $roleOverrides -}}
{{- $roles := default (dict) $auth.roles -}}
{{- range $name, $definition := $roleOverrides -}}
{{- $_ := set $roles $name $definition -}}
{{- end -}}
{{- $_ := set $auth "roles" $roles -}}
{{- end -}}
{{- if empty (get $auth "policy_decision_point_base_url") -}}
{{- $_ := set $auth "policy_decision_point_base_url" (get $config.platform "base_url") -}}
{{- $_ := set $config "auth" $auth -}}
{{- end -}}
{{ tpl ($config | toYaml) . }}
{{- end -}}

{{/* --reuse-values may supply defaults from before this feature existed. */}}
{{- define "nemo-helix.sessionEncryptionKeyConfig" -}}
{{- $key := (default dict .Values.secrets).sessionEncryptionKey | default dict -}}
{{- if and (hasKey $key "generate") (not (kindIs "bool" $key.generate)) -}}
{{- fail "secrets.sessionEncryptionKey.generate must be a boolean" -}}
{{- end -}}
{{- toYaml (mergeOverwrite (dict "generate" false "existingSecret" (dict "name" "" "key" "session-encryption-key")) $key) -}}
{{- end -}}

{{- define "nemo-helix.sessionEncryptionSecretName" -}}
{{- $key := include "nemo-helix.sessionEncryptionKeyConfig" . | fromYaml -}}
{{- if and $key.generate $key.existingSecret.name -}}
{{- fail "set only one of secrets.sessionEncryptionKey.generate and secrets.sessionEncryptionKey.existingSecret.name" -}}
{{- else if and $key.generate .Values.api.enabled -}}
{{- printf "%s-web-key" .Release.Name -}}
{{- else -}}
{{- $key.existingSecret.name -}}
{{- end -}}
{{- end -}}

{{/*
Calculate the config from structured and unrendered base platform, with overrides.

The chart's own executors are added after the merge, which replaces lists: merged, a user's list would drop them.
That covers its Jobs execution profiles (nemo-helix.chartExecutors and `cpu/gym`) and its OpenShell deployment executor
(nemo-helix.openshell.deploymentExecutors). A user's entry with the same key replaces the chart's.

When chart-managed token signing is active, auth.token_signing.private_key_file is wired to the mounted Secret path.
*/}}
{{- define "nemo-helix.calculatedConfig" -}}
{{- $mergedYaml := include "nemo-helix.mergedConfig" . -}}
{{- if include "nemo-helix.tokenSigningMountEnabled" . -}}
{{- $config := $mergedYaml | fromYaml -}}
{{- $auth := default (dict) $config.auth -}}
{{- $tokenSigning := default (dict) (get $auth "token_signing") -}}
{{- if empty (get $tokenSigning "private_key_file") -}}
{{- $_ := set $tokenSigning "private_key_file" (include "nemo-helix.tokenSigningPrivateKeyFile" .) -}}
{{- $_ := set $auth "token_signing" $tokenSigning -}}
{{- $_ := set $config "auth" $auth -}}
{{- end -}}
{{ $config | toYaml }}
{{- else -}}
{{ $mergedYaml }}
{{- end -}}
{{- end -}}

{{/*
`items` plus each entry of `extra` whose key, the values of `keys` joined, no item already has. A YAML list.
*/}}
{{- define "nemo-helix.appendMissing" -}}
{{- $items := .items -}}
{{- $keys := .keys -}}
{{- $taken := dict -}}
{{- range $items }}
{{- $_ := set $taken (include "nemo-helix.itemKey" (dict "item" . "keys" $keys)) true -}}
{{- end }}
{{- range .extra }}
{{- if not (hasKey $taken (include "nemo-helix.itemKey" (dict "item" . "keys" $keys))) }}
{{- $items = append $items . -}}
{{- end }}
{{- end }}
{{ toYaml $items }}
{{- end -}}

{{- define "nemo-helix.itemKey" -}}
{{- $item := .item -}}
{{- $parts := list -}}
{{- range .keys }}
{{- $parts = append $parts (toString (get $item .)) -}}
{{- end }}
{{- join "/" $parts -}}
{{- end -}}

{{/*
The OpenShell deployment executor, as a YAML list, once `openshell.gatewayEndpoint` names a gateway.
*/}}
{{- define "nemo-helix.openshell.deploymentExecutors" -}}
{{- with (default dict .Values.openshell).gatewayEndpoint }}
- name: openshell
  backend: openshell
  config:
    gateway_endpoint: {{ . | quote }}
    platform_egress:
      host: {{ printf "%s.%s.svc.cluster.local" (include "nhx-api.api-servicename" $) $.Release.Namespace | quote }}
      port: {{ $.Values.api.service.port }}
    serve_workdir: /tmp
{{- end }}
{{- end -}}

{{/*
Jobs execution profiles the chart adds, as a YAML list. Only the builder's, so far.
*/}}
{{- define "nemo-helix.chartExecutors" -}}
{{ include "nemo-helix.builder.executors" . }}
{{- end -}}

{{/*
Calculate the config from the unrendered base platform, before any overrides
*/}}
{{- define "nemo-helix.unstructuredConfig" -}}
{{ include (print $.Template.BasePath "/_config-render.tpl") . }}
{{- end -}}

{{/*
Determine if authentication is enabled from the calculated platform config (platformConfig.auth.enabled).
Returns "true" when auth is enabled, empty string otherwise. Use with: {{- if include "nemo-helix.authEnabled" . }}
*/}}
{{- define "nemo-helix.authEnabled" -}}
{{- $config := include "nemo-helix.calculatedConfig" . | fromYaml -}}
{{- if and $config $config.auth (eq $config.auth.enabled true) -}}
true
{{- end -}}
{{- end -}}

{{/*
Determine if the calculated platform config uses the embedded PDP provider.
Returns "true" when auth is enabled and auth.policy_decision_point_provider is "embedded".
*/}}
{{- define "nemo-helix.embeddedPdpEnabled" -}}
{{- $config := include "nemo-helix.calculatedConfig" . | fromYaml -}}
{{- if and $config $config.auth (eq $config.auth.enabled true) (eq $config.auth.policy_decision_point_provider "embedded") -}}
true
{{- end -}}
{{- end -}}

{{- define "nemo-helix.workloadIdentityEnabled" -}}
{{- $config := include "nemo-helix.calculatedConfig" . | fromYaml -}}
{{- $auth := default (dict) $config.auth -}}
{{- $oidc := default (dict) (get $auth "oidc") -}}
{{- $workload := default (dict) (get $oidc "workload") -}}
{{- if and (eq (get $auth "enabled") true) (not (empty $workload)) -}}
true
{{- end -}}
{{- end -}}

{{- define "nemo-helix.directBearerIngressEnabled" -}}
{{- $config := include "nemo-helix.calculatedConfig" . | fromYaml -}}
{{- $auth := default (dict) $config.auth -}}
{{- $direct := get $auth "direct_bearer_ingress" -}}
{{- if and (eq (get $auth "enabled") true) (kindIs "bool" $direct) $direct -}}
true
{{- end -}}
{{- end -}}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
*/}}
{{- define "nemo-helix.fullname" -}}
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

{{/* Truncate fullname before appending suffix so long release names do not collide at 63 chars. */}}
{{- define "nemo-helix.suffixedName" -}}
{{- $maxPrefix := sub 63 (len .suffix) | int -}}
{{- printf "%s%s" (include "nemo-helix.fullname" .root | trunc $maxPrefix | trimSuffix "-") .suffix -}}
{{- end -}}

{{/*
Create the name of the configmap to use
*/}}
{{- define "nemo-helix.platform-configmap" -}}
{{- printf "%s-config" (include "nemo-helix.fullname" .) }}
{{- end }}

{{/*
Default backend service name for ingress/HTTPRoute/OpenShift Route.
When auth and Envoy proxy are enabled, returns the Envoy service name; otherwise the API service name.
Use in values (e.g. ingress.hosts[].paths[].service) with tpl so routing points to the correct backend.
*/}}
{{- define "nemo-helix.ingressBackendService" -}}
{{- if and (include "nemo-helix.authEnabled" .) .Values.envoyProxy.enabled -}}
{{ include "nhx-envoy.servicename" . }}
{{- else -}}
{{ include "nhx-api.api-servicename" . }}
{{- end -}}
{{- end -}}

{{/*
Default backend port for ingress/HTTPRoute/OpenShift Route.
When auth and Envoy proxy are enabled, returns the Envoy service port; otherwise the API service port.
Use in values (e.g. ingress.hosts[].paths[].port) with tpl so routing points to the correct backend.
*/}}
{{- define "nemo-helix.ingressBackendPort" -}}
{{- if and (include "nemo-helix.authEnabled" .) .Values.envoyProxy.enabled -}}
{{ .Values.envoyProxy.service.port }}
{{- else -}}
{{ .Values.api.service.port }}
{{- end -}}
{{- end -}}

{{/*
Bind address for in-cluster platform runner pods.
*/}}
{{- define "nemo-helix.bindHost" -}}
{{- $config := include "nemo-helix.calculatedConfig" . | fromYaml -}}
{{- dig "service" "host" "" $config | default (include "nemo-helix.networkBindHost" .) -}}
{{- end -}}

{{/*
Internal API URL for pods that need to call the platform API service.
*/}}
{{- define "nemo-helix.internalBaseUrl" -}}
{{- printf "http://%s:%s" (include "nhx-api.api-servicename" .) (toString .Values.api.service.port) -}}
{{- end -}}

{{/*
Effective platform API URL for pods and managed workloads.
*/}}
{{- define "nemo-helix.platformBaseUrl" -}}
{{- $config := include "nemo-helix.calculatedConfig" . | fromYaml -}}
{{- get $config.platform "base_url" | trimSuffix "/" -}}
{{- end -}}

{{/*
Client-facing platform origin: platform.advertised_base_url when set, otherwise
platform.base_url. Pods whose NHX_BASE_URL differs (the API pod under embedded
PDP) must advertise this value so every pod derives the same public URLs and
workload token issuer.
*/}}
{{- define "nemo-helix.advertisedBaseUrl" -}}
{{- $config := include "nemo-helix.calculatedConfig" . | fromYaml -}}
{{- $platform := default (dict) $config.platform -}}
{{- default (get $platform "base_url") (get $platform "advertised_base_url") | trimSuffix "/" -}}
{{- end -}}

{{/*
Loopback API URL for the API pod itself when embedded auth must call back into the
local process instead of the cluster Service.
*/}}
{{- define "nemo-helix.apiLoopbackBaseUrl" -}}
{{- printf "http://localhost:%s" (toString .Values.api.service.port) -}}
{{- end -}}

{{/*
Protect the OIDC profile identity header even when an upgrade reuses a custom trusted-header list.
*/}}
{{- define "nemo-helix.envoyTrustedHeaders" -}}
{{- concat (default (list) .Values.envoyProxy.trustedHeaders) (list "x-nhx-client-profile-id") | uniq | toYaml -}}
{{- end -}}

{{/*
Validate that Envoy retires idle upstream API connections before Uvicorn closes
them. This avoids reusing a backend connection that the API already dropped.
*/}}
{{- define "nemo-helix.validateEnvoyKeepAliveTimeouts" -}}
{{- if and .Values.api.enabled (include "nemo-helix.authEnabled" .) .Values.envoyProxy.enabled -}}
{{- $apiKeepAliveSeconds := .Values.api.server.keepAliveTimeoutSeconds | int -}}
{{- if lt $apiKeepAliveSeconds 1 -}}
{{- fail "api.server.keepAliveTimeoutSeconds must be greater than 0" -}}
{{- end -}}
{{- $upstreamIdle := .Values.envoyProxy.timeouts.upstreamIdle | toString -}}
{{- if not (regexMatch "^[1-9][0-9]*s$" $upstreamIdle) -}}
{{- fail "envoyProxy.timeouts.upstreamIdle must be a positive whole-second duration like \"4s\"" -}}
{{- end -}}
{{- $upstreamIdleSeconds := trimSuffix "s" $upstreamIdle | int -}}
{{- if ge $upstreamIdleSeconds $apiKeepAliveSeconds -}}
{{- fail (printf "envoyProxy.timeouts.upstreamIdle (%s) must be less than api.server.keepAliveTimeoutSeconds (%ds)" $upstreamIdle $apiKeepAliveSeconds) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Pod annotations
*/}}
{{- define "nemo-helix.podAnnotations" -}}
checksum/config: {{ include (print $.Template.BasePath "/platform-configmap.yaml") . | sha256sum }}
{{- end -}}

{{/*
Name of the Secret containing API environment values or the secrets service
default encryption key. Existing default-encryption-key Secrets are mounted with
secretKeyRef instead of envFrom.
*/}}
{{- define "nemo-helix.apiEnvSecretName" -}}
{{- .Values.envFromSecret | default (include "nemo-helix.defaultEncryptionKeyExistingSecretName" .) | default (printf "%s-api-env" (include "nemo-helix.fullname" .)) -}}
{{- end -}}

{{/*
Environment variable name used by the secrets service secret_key provider.
*/}}
{{- define "nemo-helix.defaultEncryptionKeyEnvName" -}}
NHX_SECRETS_DEFAULT_ENCRYPTION_KEY
{{- end -}}

{{/*
Existing Secret name for the secrets service default encryption key.
*/}}
{{- define "nemo-helix.defaultEncryptionKeyExistingSecretName" -}}
{{- .Values.secrets.defaultEncryptionKey.existingSecret.name | default "" -}}
{{- end -}}

{{/*
Secret key that contains the secrets service default encryption key.
*/}}
{{- define "nemo-helix.defaultEncryptionKeySecretKey" -}}
{{- if include "nemo-helix.defaultEncryptionKeyExistingSecretName" . -}}
{{- .Values.secrets.defaultEncryptionKey.existingSecret.key | default (include "nemo-helix.defaultEncryptionKeyEnvName" .) -}}
{{- else -}}
{{- include "nemo-helix.defaultEncryptionKeyEnvName" . -}}
{{- end -}}
{{- end -}}

{{/*
Whether the chart should generate the API env Secret through a pre-install hook.
Generation is install-only. On upgrade, a missing generated key is unrecoverable
without restoring the original key or rotating/re-encrypting secrets through the
supported admin flow, so the chart must not generate a replacement.
*/}}
{{- define "nemo-helix.generateDefaultEncryptionKey" -}}
{{- if and .Release.IsInstall (not .Values.envFromSecret) (not (include "nemo-helix.defaultEncryptionKeyExistingSecretName" .)) (not .Values.secrets.defaultEncryptionKey.value) .Values.secrets.defaultEncryptionKey.generated.enabled -}}
true
{{- end -}}
{{- end -}}

{{/*
Whether an upgrade should require the generated API env Secret to already exist.
*/}}
{{- define "nemo-helix.requireExistingGeneratedDefaultEncryptionKey" -}}
{{- if and .Release.IsUpgrade (not .Values.envFromSecret) (not (include "nemo-helix.defaultEncryptionKeyExistingSecretName" .)) (not .Values.secrets.defaultEncryptionKey.value) .Values.secrets.defaultEncryptionKey.generated.enabled -}}
true
{{- end -}}
{{- end -}}

{{/*
Name shared by the key generation hook RBAC and Job resources.
*/}}
{{- define "nemo-helix.defaultEncryptionKeyGeneratorName" -}}
{{- printf "%s-api-env-keygen" (include "nemo-helix.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
ServiceAccount name for the key generation hook.
*/}}
{{- define "nemo-helix.defaultEncryptionKeyGeneratorServiceAccountName" -}}
{{- if .Values.secrets.defaultEncryptionKey.generated.serviceAccount.create -}}
{{- default (include "nemo-helix.defaultEncryptionKeyGeneratorName" .) .Values.secrets.defaultEncryptionKey.generated.serviceAccount.name -}}
{{- else -}}
{{- required "secrets.defaultEncryptionKey.generated.serviceAccount.name is required when secrets.defaultEncryptionKey.generated.serviceAccount.create is false" .Values.secrets.defaultEncryptionKey.generated.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/*
Return "true" if an env map or list (.env) defines .name with a non-empty entry.
*/}}
{{- define "nemo-helix.envHasKey" -}}
{{- $name := .name -}}
{{- if and .env (kindIs "map" .env) -}}
{{- if hasKey .env $name -}}
{{- $val := index .env $name -}}
{{- if or (and (kindIs "map" $val) (not (empty $val))) (and (not (kindIs "map" $val)) (not (empty ($val | toString | trim)))) -}}
true
{{- end -}}
{{- end -}}
{{- else if and .env (kindIs "slice" .env) -}}
{{- $found := false -}}
{{- range .env -}}
{{- if and (kindIs "map" .) (eq (get . "name" | toString) $name) -}}
{{- $hasValue := not (empty (default "" (get . "value") | toString | trim)) -}}
{{- $hasValueFrom := not (empty (get . "valueFrom")) -}}
{{- if or $hasValue $hasValueFrom -}}
{{- $found = true -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $found -}}
true
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Existing Secret name for the auth token signing RSA private key.
*/}}
{{- define "nemo-helix.tokenSigningExistingSecretName" -}}
{{- $tokenSigning := default (dict) (get (default (dict) .Values.secrets) "tokenSigning") -}}
{{- $existing := default (dict) (get $tokenSigning "existingSecret") -}}
{{- default "" (get $existing "name") | toString | trim -}}
{{- end -}}

{{/*
Default name of the chart-generated Kubernetes Secret holding the auth token signing RSA private key.
*/}}
{{- define "nemo-helix.tokenSigningGeneratedSecretName" -}}
{{- printf "%s-token-signing" (include "nemo-helix.fullname" . | trunc 49 | trimSuffix "-") -}}
{{- end -}}

{{/*
Name of the Kubernetes Secret holding the auth token signing RSA private key.
*/}}
{{- define "nemo-helix.tokenSigningSecretName" -}}
{{- $existing := include "nemo-helix.tokenSigningExistingSecretName" . -}}
{{- if $existing -}}
{{- $existing -}}
{{- else -}}
{{- include "nemo-helix.tokenSigningGeneratedSecretName" . -}}
{{- end -}}
{{- end -}}

{{/*
Key within the token signing Secret that contains the PEM-encoded RSA private key.
*/}}
{{- define "nemo-helix.tokenSigningSecretKey" -}}
{{- $tokenSigning := default (dict) (get (default (dict) .Values.secrets) "tokenSigning") -}}
{{- $existing := default (dict) (get $tokenSigning "existingSecret") -}}
{{- if include "nemo-helix.tokenSigningExistingSecretName" . -}}
{{- default "private-key.pem" (get $existing "key") | toString | trim -}}
{{- else -}}
private-key.pem
{{- end -}}
{{- end -}}

{{/*
Directory where the chart mounts the token signing Secret.
*/}}
{{- define "nemo-helix.tokenSigningMountPath" -}}
{{- $tokenSigning := default (dict) (get (default (dict) .Values.secrets) "tokenSigning") -}}
{{- $raw := default "/etc/nhx/token-signing" (get $tokenSigning "mountPath") | toString | trim -}}
{{- if eq $raw "/" -}}
/
{{- else -}}
{{- $raw | trimSuffix "/" -}}
{{- end -}}
{{- end -}}

{{/*
File path of the chart-mounted token signing RSA private key inside pods.
*/}}
{{- define "nemo-helix.tokenSigningPrivateKeyFile" -}}
{{- printf "%s/private-key.pem" (include "nemo-helix.tokenSigningMountPath" .) -}}
{{- end -}}

{{/*
Compute whether the chart mounts and/or generates the auth token signing RSA key Secret.
Returns a YAML map with keys: mountEnabled, workloadMountEnabled, generateSecret.
*/}}
{{- define "nemo-helix.tokenSigningState" -}}
{{- $config := include "nemo-helix.mergedConfig" . | fromYaml -}}
{{- $auth := default (dict) $config.auth -}}
{{- $authEnabled := eq (dig "enabled" false $auth | toString | lower) "true" -}}
{{- $mountEnabled := false -}}
{{- $workloadMountEnabled := false -}}
{{- $generateSecret := false -}}
{{- if $authEnabled -}}
{{- $oidc := default (dict) (get $auth "oidc") -}}
{{- $workload := default (dict) (get $oidc "workload") -}}
{{- $accessKeys := default (dict) (get $auth "access_keys") -}}
{{- $tokenSigningConfig := default (dict) (get $auth "token_signing") -}}
{{- $workloadEnabled := not (empty $workload) -}}
{{- $accessKeysEnabled := eq (dig "enabled" false $accessKeys | toString | lower) "true" -}}
{{- $userTokenSigningEnabled := include "nemo-helix.oidcUserTokenSigningEnabled" $oidc -}}
{{- $sharedEnvPlatformKey := include "nemo-helix.envHasKey" (dict "env" .Values.env "name" "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE") -}}
{{- $sharedEnvWorkloadKey := include "nemo-helix.envHasKey" (dict "env" .Values.env "name" "NHX_AUTH_OIDC__WORKLOAD__TOKEN_PRIVATE_KEY_FILE") -}}
{{- $apiEnvPlatformKey := include "nemo-helix.envHasKey" (dict "env" .Values.api.env "name" "NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE") -}}
{{- $apiEnvWorkloadKey := include "nemo-helix.envHasKey" (dict "env" .Values.api.env "name" "NHX_AUTH_OIDC__WORKLOAD__TOKEN_PRIVATE_KEY_FILE") -}}
{{- $configuredPlatformKeyFile := or (default "" (get $tokenSigningConfig "private_key_file") | toString | trim) $sharedEnvPlatformKey -}}
{{- $configuredWorkloadKeyFile := or (default "" (get $workload "token_private_key_file") | toString | trim) $sharedEnvWorkloadKey -}}
{{- $apiConfiguredPlatformKeyFile := or $configuredPlatformKeyFile $apiEnvPlatformKey -}}
{{- $existingSecretName := include "nemo-helix.tokenSigningExistingSecretName" . -}}
{{- $tokenSigningValues := default (dict) (get (default (dict) .Values.secrets) "tokenSigning") -}}
{{- $generatedValues := default (dict) (get $tokenSigningValues "generated") -}}
{{- $generateEnabled := ne (dig "enabled" true $generatedValues | toString | lower) "false" -}}
{{- $workloadNeedsSharedKey := and $workloadEnabled (not $configuredWorkloadKeyFile) (not $configuredPlatformKeyFile) -}}
{{- $platformFeatureNeedsSharedKey := and (or $accessKeysEnabled $userTokenSigningEnabled) (not $apiConfiguredPlatformKeyFile) -}}
{{- $needsAnyActiveWorkloadPod := or .Values.api.enabled .Values.core.enabled -}}
{{- if $existingSecretName -}}
{{- $mountEnabled = true -}}
{{- $workloadMountEnabled = and $workloadEnabled (not $configuredWorkloadKeyFile) -}}
{{- else if and $generateEnabled (or (and $workloadNeedsSharedKey $needsAnyActiveWorkloadPod) (and $platformFeatureNeedsSharedKey .Values.api.enabled)) -}}
{{- $mountEnabled = true -}}
{{- $workloadMountEnabled = $workloadNeedsSharedKey -}}
{{- $generateSecret = true -}}
{{- end -}}
{{- if and $workloadMountEnabled (or $apiEnvPlatformKey $apiEnvWorkloadKey) -}}
{{- fail "api.env cannot set NHX_AUTH_TOKEN_SIGNING__PRIVATE_KEY_FILE or NHX_AUTH_OIDC__WORKLOAD__TOKEN_PRIVATE_KEY_FILE when the chart manages workload signing because api.env only reaches the API pod (not core-controller or platform-seed); use secrets.tokenSigning.existingSecret to share a pre-existing Secret across all signing pods, or configure platformConfig.auth.token_signing.private_key_file (or top-level env) with manual mounts on every signing pod" -}}
{{- end -}}
{{- end -}}
{{- toYaml (dict "mountEnabled" $mountEnabled "workloadMountEnabled" $workloadMountEnabled "generateSecret" $generateSecret) -}}
{{- end -}}

{{/*
Whether the chart should mount the token signing Secret on the API pod and wire auth.token_signing.private_key_file.
*/}}
{{- define "nemo-helix.tokenSigningMountEnabled" -}}
{{- if (include "nemo-helix.tokenSigningState" . | fromYaml).mountEnabled -}}
true
{{- end -}}
{{- end -}}

{{/*
Whether the chart should also mount the token signing Secret on workload-signing pods (controller and platform-seed).
*/}}
{{- define "nemo-helix.tokenSigningWorkloadMountEnabled" -}}
{{- if (include "nemo-helix.tokenSigningState" . | fromYaml).workloadMountEnabled -}}
true
{{- end -}}
{{- end -}}

{{/*
Whether the chart should generate and manage the token signing RSA key Secret.
*/}}
{{- define "nemo-helix.tokenSigningGenerateSecret" -}}
{{- if (include "nemo-helix.tokenSigningState" . | fromYaml).generateSecret -}}
true
{{- end -}}
{{- end -}}

{{/*
Volume definition for the chart-managed token signing RSA private key Secret.
*/}}
{{- define "nemo-helix.tokenSigningVolume" -}}
- name: token-signing-key
  secret:
    secretName: {{ include "nemo-helix.tokenSigningSecretName" . | quote }}
    items:
      - key: {{ include "nemo-helix.tokenSigningSecretKey" . | quote }}
        path: private-key.pem
{{- end -}}

{{/*
VolumeMount definition for the chart-managed token signing RSA private key Secret.
*/}}
{{- define "nemo-helix.tokenSigningVolumeMount" -}}
- name: token-signing-key
  mountPath: {{ include "nemo-helix.tokenSigningMountPath" . | quote }}
  readOnly: true
{{- end -}}

{{/*
Image Pull Secrets
*/}}
{{- define "nemo-common.imagepullsecrets" -}}
{{- with .Values.imagePullSecrets -}}
{{- toYaml . -}}
{{- end -}}
{{- end }}

{{/*
JSON list of image pull secret names for scripts that create pods.
*/}}
{{- define "nemo-common.imagepullsecretnames" -}}
{{- $names := list -}}
{{- range .Values.imagePullSecrets -}}
{{- $names = append $names .name -}}
{{- end -}}
{{- toJson $names -}}
{{- end }}

{{/*
Embedded PostgreSQL full name (service and secret name when postgresql.enabled).
*/}}
{{- define "nemo-common.postgresql.fullname" -}}
{{- printf "%s-postgres" (include "nemo-helix.fullname" . | trunc 54 | trimSuffix "-") -}}
{{- end -}}

{{/*
Name of the service account to use for the embedded PostgreSQL pod.
*/}}
{{- define "nemo-common.postgresql.serviceAccountName" -}}
{{- if .Values.postgresql.serviceAccount.create -}}
{{- default (printf "%s-postgres" (include "nemo-helix.fullname" .)) .Values.postgresql.serviceAccount.name }}
{{- else -}}
{{- default "default" .Values.postgresql.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
PostgreSQL Hostname
*/}}
{{- define "nemo-common.postgresql.host" -}}
{{- if .Values.postgresql.enabled -}}
{{ include "nemo-common.postgresql.fullname" . }}
{{- else -}}
{{ .Values.externalDatabase.host }}
{{- end -}}
{{- end -}}

{{/*
nemo-common.database.port chooses between externalDatabase and the embedded postgresql port
*/}}
{{- define "nemo-common.postgresql.port" -}}
{{- if .Values.postgresql.enabled -}}
{{- printf "%d" (.Values.postgresql.service.port | int) -}}
{{- else -}}
{{- printf "%d" (.Values.externalDatabase.port | int) -}}
{{- end -}}
{{- end -}}

{{/*
nemo-common.database.user chooses between externalDatabase and the embedded postgresql user values
*/}}
{{- define "nemo-common.postgresql.user" -}}
{{- if .Values.postgresql.enabled -}}
{{- print .Values.postgresql.auth.username -}}
{{- else -}}
{{- print .Values.externalDatabase.user -}}
{{- end -}}
{{- end -}}

{{/*
nemo-common.database.name chooses between externalDatabase and the embedded postgresql db name values
*/}}
{{- define "nemo-common.postgresql.name" -}}
{{- if .Values.postgresql.enabled -}}
{{- print .Values.postgresql.auth.database -}}
{{- else -}}
{{- print .Values.externalDatabase.database -}}
{{- end -}}
{{- end -}}

{{/*
nemo-common.database.secret-name chooses between externalDatabase and the embedded postgresql existing secret values
*/}}
{{- define "nemo-common.postgresql.secret-name" -}}
{{- if .Values.postgresql.enabled -}}
{{- if .Values.postgresql.auth.existingSecret -}}
{{- print .Values.postgresql.auth.existingSecret -}}
{{- else -}}
{{ include "nemo-common.postgresql.fullname" . }}
{{- end -}}
{{- else if .Values.externalDatabase.existingSecret -}}
{{- print .Values.externalDatabase.existingSecret -}}
{{- end -}}
{{- end -}}

{{/*
nemo-common.database.password-key chooses between externalDatabase and the embedded postgresql existing secret key values
*/}}
{{- define "nemo-common.postgresql.password-key" -}}
{{- if .Values.postgresql.enabled -}}
{{- if .Values.postgresql.auth.existingSecret -}}
{{- print (.Values.postgresql.auth.existingSecretPasswordKey | default "password") -}}
{{- else -}}
{{- print "password" -}}
{{- end -}}
{{- else -}}
{{- print .Values.externalDatabase.existingSecretPasswordKey -}}
{{- end -}}
{{- end -}}

{{/*
nemo-common.database.password generates a POSTGRES_DB_PASSWORD environment value if a full URI isn't used
*/}}
{{- define "nemo-common.postgresql.password" -}}
{{- if not (and .Values.externalDatabase.uriSecret .Values.externalDatabase.uriSecret.name .Values.externalDatabase.uriSecret.key) }}
- name: POSTGRES_DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "nemo-common.postgresql.secret-name" .}}
      key: {{ include "nemo-common.postgresql.password-key" .}}
{{- end }}
{{- end -}}

{{/*
Embedded ClickHouse full name (service and generated secret name).
*/}}
{{- define "nemo-common.clickhouse.fullname" -}}
{{- printf "%s-clickhouse" (include "nemo-helix.fullname" . | trunc 51 | trimSuffix "-") -}}
{{- end -}}

{{/*
Name of the service account to use for the embedded ClickHouse pod.
*/}}
{{- define "nemo-common.clickhouse.serviceAccountName" -}}
{{- if .Values.clickhouse.serviceAccount.create -}}
{{- default (include "nemo-common.clickhouse.fullname" .) .Values.clickhouse.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.clickhouse.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/*
Whether the embedded ClickHouse should be rendered.
*/}}
{{- define "nemo-common.clickhouse.enabled" -}}
{{- if .Values.clickhouse.enabled -}}
true
{{- end -}}
{{- end -}}

{{/*
ClickHouse HTTP URL used by Intake.
*/}}
{{- define "nemo-common.clickhouse.url" -}}
{{- if .Values.clickhouse.enabled -}}
{{- printf "http://%s:%d" (include "nemo-common.clickhouse.fullname" .) (.Values.clickhouse.service.httpPort | int) -}}
{{- else -}}
{{- $host := required "externalClickhouse.host is required when clickhouse.enabled=false" .Values.externalClickhouse.host -}}
{{- if and (contains ":" $host) (not (hasPrefix "[" $host)) -}}
{{- $host = printf "[%s]" $host -}}
{{- end -}}
{{- $scheme := ternary "https" "http" .Values.externalClickhouse.secure -}}
{{- printf "%s://%s:%d" $scheme $host (.Values.externalClickhouse.port | int) -}}
{{- end -}}
{{- end -}}

{{/*
ClickHouse username used by Intake.
*/}}
{{- define "nemo-common.clickhouse.user" -}}
{{- if .Values.clickhouse.enabled -}}
{{- .Values.clickhouse.auth.username -}}
{{- else -}}
{{- .Values.externalClickhouse.user -}}
{{- end -}}
{{- end -}}

{{/*
ClickHouse database used by Intake.
*/}}
{{- define "nemo-common.clickhouse.database" -}}
{{- if .Values.clickhouse.enabled -}}
{{- .Values.clickhouse.auth.database -}}
{{- else -}}
{{- .Values.externalClickhouse.database -}}
{{- end -}}
{{- end -}}

{{/*
Secret containing the ClickHouse password used by Intake.
*/}}
{{- define "nemo-common.clickhouse.secretName" -}}
{{- if .Values.clickhouse.enabled -}}
{{- default (include "nemo-common.clickhouse.fullname" .) .Values.clickhouse.auth.existingSecret -}}
{{- else -}}
{{- required "externalClickhouse.existingSecret is required when clickhouse.enabled=false" .Values.externalClickhouse.existingSecret -}}
{{- end -}}
{{- end -}}

{{/*
Key containing the ClickHouse password used by Intake.
*/}}
{{- define "nemo-common.clickhouse.passwordKey" -}}
{{- if .Values.clickhouse.enabled -}}
{{- if .Values.clickhouse.auth.existingSecret -}}
{{- .Values.clickhouse.auth.existingSecretPasswordKey | default "password" -}}
{{- else -}}
password
{{- end -}}
{{- else -}}
{{- required "externalClickhouse.existingSecretPasswordKey is required when clickhouse.enabled=false" .Values.externalClickhouse.existingSecretPasswordKey -}}
{{- end -}}
{{- end -}}

{{/*
nemo-common.otel-env generates an env var array from the top-level telemetry configuration.
Follows the specification at https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/

Usage:
  {{ include "nemo-common.otel-env" (dict "root" $ "local" .Values) }}
*/}}
{{- define "nemo-common.otel-env" -}}
{{- $root := .root -}}
{{- $local := .local -}}
{{- $globalOtel := $root.Values.telemetry | default dict -}}
{{- $localOtel := $local.telemetry | default dict -}}

{{- $merged := dict -}}
{{- range $k, $v := $globalOtel }}
  {{- $_ := set $merged $k $v }}
{{- end }}
{{- range $k, $v := $localOtel }}
  {{- $_ := set $merged $k $v }}
{{- end }}

{{- range $key, $val := $merged }}
{{- if not (kindIs "invalid" $val) }}
- name: {{ $key }}
  value: {{ $val | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
nemo-common.podSecurityContext merges global podSecurityContext with component-specific podSecurityContext.
Component values override global values.

Set "globalIds" to true for components whose runAsUser/runAsGroup are chart defaults rather
than user choices: an explicit global runAsUser/runAsGroup then wins over the component's value.

Usage:
  {{ include "nemo-common.podSecurityContext" (dict "global" .Values.podSecurityContext "local" .Values.api.podSecurityContext) }}
*/}}
{{- define "nemo-common.podSecurityContext" -}}
{{- $global := .global | default dict -}}
{{- $local := .local | default dict -}}
{{- $merged := mergeOverwrite (deepCopy $global) $local -}}
{{- if .globalIds }}
{{- range $key := list "runAsUser" "runAsGroup" }}
{{- if hasKey $global $key }}
{{- $_ := set $merged $key (get $global $key) }}
{{- end }}
{{- end }}
{{- end }}
{{- if and .defaultFsGroupFromRunAsGroup (not (hasKey $merged "fsGroup")) (ne $merged.runAsGroup nil) }}
{{- $_ := set $merged "fsGroup" (get $merged "runAsGroup") }}
{{- end }}
{{- if $merged }}
{{- toYaml $merged }}
{{- end }}
{{- end -}}

{{/*
nemo-common.securityContext merges global securityContext with component-specific securityContext.
Component values override global values.

seccompProfile resolves as a unit, never by recursive merge, in this order:
  1. a component seccompProfile with a type;
  2. the global seccompProfile, with a typeless component profile (for example only
     localhostProfile) merged onto it;
  3. "defaultSeccomp", when the caller passes one and neither of the above sets a type.
A recursive merge of a global Localhost profile with a component RuntimeDefault one would keep
localhostProfile, which Kubernetes rejects with RuntimeDefault.

Usage:
  {{ include "nemo-common.securityContext" (dict "global" .Values.securityContext "local" .Values.api.securityContext) }}
  {{ include "nemo-common.securityContext" (dict "global" .Values.securityContext "local" .Values.api.securityContext "defaultSeccomp" "RuntimeDefault") }}
*/}}
{{- define "nemo-common.securityContext" -}}
{{- $global := .global | default dict -}}
{{- $local := .local | default dict -}}
{{- $merged := mergeOverwrite (deepCopy $global) $local -}}
{{- if and (kindIs "map" $local.seccompProfile) (hasKey $local.seccompProfile "type") }}
{{- $_ := set $merged "seccompProfile" (deepCopy $local.seccompProfile) }}
{{- else if and .defaultSeccomp (not (and (kindIs "map" $merged.seccompProfile) (hasKey $merged.seccompProfile "type"))) }}
{{- $_ := set $merged "seccompProfile" (dict "type" .defaultSeccomp) }}
{{- end }}
{{- if $merged }}
{{- toYaml $merged }}
{{- end }}
{{- end -}}

{{/*
Determine if multi-node networking is enabled for any cloud provider.
Returns "true" if any cloud provider networking is enabled, empty string otherwise.

Usage:
  {{- if include "nemo-helix.multinodeNetworkingEnabled" . }}
*/}}
{{- define "nemo-helix.multinodeNetworkingEnabled" -}}
{{- if or .Values.multinodeNetworking.aws.enabled .Values.multinodeNetworking.azure.enabled .Values.multinodeNetworking.gcp.enabled .Values.multinodeNetworking.oci.enabled -}}
true
{{- end -}}
{{- end -}}

{{/*
The scheduler for multi-node jobs: `volcano`, `kai` or `none`, from `scheduling.scheduler`. Every template reads
it from here. The deprecated `rbac.volcanoEnabled` is mapped here only: false with `volcano` means `none`, and
true contradicts `kai` and `none`.
*/}}
{{- define "nemo-helix.distributedScheduler" -}}
{{- $scheduler := .Values.scheduling.scheduler -}}
{{- if not (has $scheduler (list "volcano" "kai" "none")) -}}
{{- fail (printf "scheduling.scheduler must be 'volcano', 'kai' or 'none', got '%v'" $scheduler) -}}
{{- end -}}
{{- $legacy := dig "volcanoEnabled" nil (.Values.rbac | default dict) -}}
{{- if and (kindIs "bool" $legacy) (ne $scheduler "volcano") $legacy -}}
{{- fail (printf "rbac.volcanoEnabled is deprecated and true contradicts scheduling.scheduler '%s'. Remove it." $scheduler) -}}
{{- else if and (kindIs "bool" $legacy) (not $legacy) (eq $scheduler "volcano") -}}
{{- $scheduler = "none" -}}
{{- end -}}
{{- if eq $scheduler "kai" -}}
{{- if not .Values.scheduling.kai.queue -}}
{{- fail "scheduling.kai.queue must be set when scheduling.scheduler is 'kai'" -}}
{{- end -}}
{{- if not .Values.scheduling.kai.schedulerName -}}
{{- fail "scheduling.kai.schedulerName must be set when scheduling.scheduler is 'kai'" -}}
{{- end -}}
{{- if not .Values.scheduling.kai.queueLabelKey -}}
{{- fail "scheduling.kai.queueLabelKey must be set when scheduling.scheduler is 'kai'" -}}
{{- end -}}
{{- end -}}
{{- $scheduler -}}
{{- end -}}

{{/*
Whether the chart's base platform config asks the jobs controller to create per-step ingress
NetworkPolicies. The resolved flag, after platformConfig overrides, is stepNetworkPoliciesConfigured.
*/}}
{{- define "nemo-helix.jobStepNetworkPoliciesEnabled" -}}
{{- if and .Values.networkPolicies.enabled .Values.networkPolicies.jobSteps.enabled -}}
true
{{- end -}}
{{- end -}}

{{/*
Whether the calculated platform config enables per-step ingress NetworkPolicies on either executor.
Reads jobs.executor_defaults.{kubernetes_job,volcano_job}.step_network_policies_enabled, so a
platformConfig override turns the controller, its NetworkPolicy RBAC, and the ValidatingAdmissionPolicy
on or off together.
*/}}
{{- define "nemo-helix.stepNetworkPoliciesConfigured" -}}
{{- $config := include "nemo-helix.calculatedConfig" . | fromYaml -}}
{{- $defaults := dig "jobs" "executor_defaults" dict $config -}}
{{- if or (dig "kubernetes_job" "step_network_policies_enabled" false $defaults) (dig "volcano_job" "step_network_policies_enabled" false $defaults) -}}
true
{{- end -}}
{{- end -}}

{{/*
The ValidatingAdmissionPolicy API version served by the cluster: GA v1 (Kubernetes 1.30+) or
v1beta1 (1.28 and 1.29, where the ValidatingAdmissionPolicy feature gate and API must be enabled).
Fails on clusters serving neither.
*/}}
{{- define "nemo-helix.validatingAdmissionPolicyApiVersion" -}}
{{- if .Capabilities.APIVersions.Has "admissionregistration.k8s.io/v1/ValidatingAdmissionPolicy" -}}
admissionregistration.k8s.io/v1
{{- else if .Capabilities.APIVersions.Has "admissionregistration.k8s.io/v1beta1/ValidatingAdmissionPolicy" -}}
admissionregistration.k8s.io/v1beta1
{{- else -}}
{{- fail "jobs.executor_defaults step_network_policies_enabled requires ValidatingAdmissionPolicy: admissionregistration.k8s.io/v1 (Kubernetes 1.30+) or v1beta1 (Kubernetes 1.28+ with the feature enabled). Set networkPolicies.jobSteps.enabled=false, or override step_network_policies_enabled to false in platformConfig, or for offline rendering pass --api-versions admissionregistration.k8s.io/v1/ValidatingAdmissionPolicy." -}}
{{- end -}}
{{- end -}}

{{/*
nemo-helix.env generates an env var array out of a dict to allow better
interleaving, easier use and default settings. It will still work if a you use
an array to render directly, but it is not recommended. It is available across
all pods.
*/}}
{{- define "nemo-helix.env" -}}
{{- if and .Values.env (kindIs "slice" .Values.env) -}}
{{- toYaml .Values.env -}}
{{- else if and .Values.env (kindIs "map" .Values.env) -}}
{{- range $k, $v := .Values.env }}
- name: {{ $k }}
  {{- if kindIs "map" $v }}
  valueFrom:
    {{ toYaml $v.valueFrom | nindent 4 | trim }}
  {{- else }}
  value: {{ $v | quote }}
  {{- end }}
{{- end }}
{{- end -}}
{{- end -}}

{{/*
nemo-helix.api.env generates an env var array out of a dict to allow better
interleaving, easier use and default settings. It will still work if a you use
an array to render directly, but it is not recommended. It is available ONLY to the api pod.
*/}}
{{- define "nemo-helix.api.env" -}}
{{- if and .Values.api.env (kindIs "slice" .Values.api.env) -}}
{{- toYaml .Values.api.env -}}
{{- else if and .Values.api.env (kindIs "map" .Values.api.env) -}}
{{- range $k, $v := .Values.api.env }}
- name: {{ $k }}
  {{- if kindIs "map" $v }}
  valueFrom:
    {{ toYaml $v.valueFrom | nindent 4 | trim }}
  {{- else }}
  value: {{ $v | quote }}
  {{- end }}
{{- end }}
{{- end -}}
{{- end -}}

{{/*
nemo-helix.controller.env generates an env var array out of a dict to allow better
interleaving, easier use and default settings. It will still work if a you use
an array to render directly, but it is not recommended. It is available ONLY to the controller pod.
*/}}
{{- define "nemo-helix.controller.env" -}}
{{- if and .Values.core.controller.env (kindIs "slice" .Values.core.controller.env) -}}
{{- toYaml .Values.core.controller.env -}}
{{- else if and .Values.core.controller.env (kindIs "map" .Values.core.controller.env) -}}
{{- range $k, $v := .Values.core.controller.env }}
- name: {{ $k }}
  {{- if kindIs "map" $v }}
  valueFrom:
    {{ toYaml $v.valueFrom | nindent 4 | trim }}
  {{- else }}
  value: {{ $v | quote }}
  {{- end }}
{{- end }}
{{- end -}}
{{- end -}}

{{/*
nemo-helix.envoyProxy.env generates an env var array from .Values.envoyProxy.env (map of
NAME: value or NAME: valueFrom: {object}). Same format as nemo-helix.api.env.
*/}}
{{- define "nemo-helix.envoyProxy.env" -}}
{{- if and .Values.envoyProxy.env (kindIs "slice" .Values.envoyProxy.env) -}}
{{- toYaml .Values.envoyProxy.env -}}
{{- else if and .Values.envoyProxy.env (kindIs "map" .Values.envoyProxy.env) -}}
{{- range $k, $v := .Values.envoyProxy.env }}
- name: {{ $k }}
  {{- if kindIs "map" $v }}
  valueFrom:
    {{ toYaml $v.valueFrom | nindent 4 | trim }}
  {{- else }}
  value: {{ $v | quote }}
  {{- end }}
{{- end }}
{{- end -}}
{{- end -}}

{{/*
Create the name of the models files auth secret (HF_TOKEN for Files service pull-through).
*/}}
{{- define "nemo-helix.modelsFilesAuthSecretName" -}}
{{- printf "%s-models-files-token" (include "nemo-helix.fullname" .) }}
{{- end }}

{{- define "nemo-helix.resolveWorkloadDirectApiEnabled" -}}
{{- if kindIs "bool" .explicit -}}
{{- if .explicit }}true{{- end -}}
{{- else if not .workloadAuth -}}
true
{{- end -}}
{{- end -}}

{{- define "nemo-helix.networkPolicies.targetNamespaces" -}}
{{- $namespaces := list .releaseNamespace -}}
{{- range .extraNamespaces | default list -}}
{{- $ns := toString . | trim -}}
{{- if and $ns (not (has $ns $namespaces)) -}}
{{- $namespaces = append $namespaces $ns -}}
{{- end -}}
{{- end -}}
{{- toYaml $namespaces -}}
{{- end -}}

{{/* Reject builder.namespace so generic jobs-egress cannot block the build supervision step's Kubernetes API access. */}}
{{- define "nemo-helix.networkPolicies.jobsNamespaces" -}}
{{- $extra := (.Values.networkPolicies.jobs | default dict).extraNamespaces -}}
{{- $namespaces := include "nemo-helix.networkPolicies.targetNamespaces" (dict "releaseNamespace" .Release.Namespace "extraNamespaces" $extra) | fromYamlArray -}}
{{- if .Values.builder.enabled -}}
{{- $buildNamespace := include "nemo-helix.builder.namespace" . -}}
{{- if has $buildNamespace $namespaces -}}
{{- fail (printf "networkPolicies.jobs.extraNamespaces must not include builder.namespace (%s); builder steps are managed separately via networkPolicies.builder and networkPolicies.api.builderSteps" $buildNamespace) -}}
{{- end -}}
{{- end -}}
{{- toYaml $namespaces -}}
{{- end -}}

{{- define "nemo-helix.networkPolicies.tlsEndpointEgressRule" -}}
{{- $tls := .Values.networkPolicies.tlsEndpoint | default dict -}}
{{- $enabled := true -}}
{{- if kindIs "bool" $tls.enabled -}}
{{- $enabled = $tls.enabled -}}
{{- end -}}
{{- $peers := $tls.peers | default list -}}
{{- $blocks := $tls.ipBlocks | default list -}}
{{- if and $enabled (or $peers $blocks) -}}
- to:
    {{- with $peers }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
    {{- range $block := $blocks }}
    - ipBlock:
        cidr: {{ $block.cidr | quote }}
        {{- with $block.except }}
        except:
          {{- toYaml . | nindent 10 }}
        {{- end }}
    {{- end }}
  {{- with $tls.ports }}
  ports:
    {{- toYaml . | nindent 4 }}
  {{- end }}
{{- end -}}
{{- end -}}
