{{/*
SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}

{{/*
The namespace builds run in.
*/}}
{{- define "nemo-helix.builder.namespace" -}}
{{- default (printf "%s-builds" .Release.Namespace) .Values.builder.namespace | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
The build steps' ServiceAccount, in the build namespace. Takes (list $ "<step>"), the step being fetch, control or push.
*/}}
{{- define "nemo-helix.builder.serviceAccountName" -}}
{{- printf "nhx-build-%s" (index . 1) -}}
{{- end -}}

{{/*
The work volume, in the build namespace.
*/}}
{{- define "nemo-helix.builder.workVolume" -}}
nhx-build-work
{{- end -}}

{{/*
The development registry's Service, in the release namespace.
*/}}
{{- define "nemo-helix.builder.devRegistryName" -}}
{{- printf "%s-builder-registry" (include "nemo-helix.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
What the chart sets in the platform config when the builder is enabled. The user's platformConfig is merged over it.
Build pods run in another namespace, so the platform's URL they get must be namespace-qualified.
*/}}
{{- define "nemo-helix.builder.platformConfig" -}}
{{- if .Values.builder.enabled }}
platform:
  base_url: {{ printf "http://%s.%s.svc:%s" (include "nhx-api.api-servicename" .) .Release.Namespace (toString .Values.api.service.port) | quote }}
{{- if .Values.builder.devRegistry.enabled }}
builder:
  # Fully qualified: registry clients, cosign's among them, speak plain HTTP by default only to a `.local` host.
  registry: {{ printf "http://%s.%s.svc.cluster.local:5000" (include "nemo-helix.builder.devRegistryName" .) .Release.Namespace | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
The builder's Jobs execution profiles, one per step, all in the build namespace on one work volume. Rendered in full:
a profile the config adds doesn't inherit executor_defaults.
*/}}
{{- define "nemo-helix.builder.executors" -}}
{{- if .Values.builder.enabled }}
{{- /* A release upgraded with --reuse-values keeps the old chart's defaults, which have no stepConfig. */}}
{{- $stepConfig := .Values.builder.stepConfig | default dict }}
{{- /* Jobs' platform-reserved env names, which fail every profile at load. test_helm_builder.py keeps them in step. */}}
{{- $reservedEnv := list
  "NEMO_JOB_ARTIFACT_BASE_PATH" "NEMO_JOB_ATTEMPT_ID" "NEMO_JOB_EPHEMERAL_TASK_STORAGE_PATH" "NEMO_JOB_FILESET"
  "NEMO_JOB_ID" "NEMO_JOB_PERSISTENT_JOB_STORAGE_PATH" "NEMO_JOB_SECRETS" "NEMO_JOB_STEP"
  "NEMO_JOB_STEP_CONFIG_FILE_PATH" "NEMO_JOB_STEP_CONFIG_STORAGE_PATH" "NEMO_JOB_TASK" "NEMO_JOB_UID"
  "NEMO_JOB_WORKSPACE" "NEMO_WORKLOAD_TOKEN" "NEMO_WORKLOAD_TOKEN_FILE" "NHX_ACCESS_TOKEN"
  "NHX_ACCESS_TOKEN_FILE" "NHX_ADVERTISED_BASE_URL" "NHX_AUTH_URL" "NHX_BASE_URL" "NHX_CONFIG_WARNINGS_DISABLED"
  "NHX_JOB_LAUNCHER_APPLICATION_LOG_ENV"
  "NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT" "NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE"
  "NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID" "NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL"
  "NHX_FILES_URL" "NHX_JOBS_URL" "NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT" "NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH"
  "NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT" "NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT" "NHX_JOB_LOGS_ENDPOINT" "NHX_MODELS_URL"
  "NHX_PRINCIPAL" "NHX_SECRETS_URL" "NHX_TASK_CONFIG" "NHX_WORKLOAD_IDENTITY_TOKEN_FILE"
  "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" "OTEL_EXPORTER_OTLP_LOGS_HEADERS" "OTEL_LOGS_EXPORTER" "OTEL_SERVICE_NAME"
}}
{{- range $name, $_ := $stepConfig.env }}
{{- if or (has $name $reservedEnv) (regexMatch "^(NEMO|NHX)_(WORKLOAD|WORKFLOW)_" $name) }}
{{- fail (printf "builder.stepConfig.env: %s is platform-reserved; Jobs sets it" $name) }}
{{- end }}
{{- end }}
{{- /* Jobs takes its own spelling. Helm's (mountPath, secretName) would render, then fail every profile at load. */}}
{{- range $stepConfig.additionalVolumeMounts }}
{{- if not (and .name .mount_path) }}
{{- fail "builder.stepConfig.additionalVolumeMounts: each entry needs name and mount_path (Jobs' spelling, not mountPath)" }}
{{- end }}
{{- end }}
{{- range $stepConfig.additionalVolumes }}
{{- if not .name }}
{{- fail "builder.stepConfig.additionalVolumes: each entry needs a name" }}
{{- end }}
{{- if and .secret (not .secret.secret_name) }}
{{- fail "builder.stepConfig.additionalVolumes: a secret volume needs secret_name (Jobs' spelling, not secretName)" }}
{{- end }}
{{- end }}
{{- /* Jobs' keys are snake_case, so a camelCase key (readOnly, defaultMode, configMap) is Helm's spelling. Jobs drops or rejects it. */}}
{{- range $entry := concat ($stepConfig.additionalVolumeMounts | default list) ($stepConfig.additionalVolumes | default list) }}
{{- range $key, $_ := $entry }}
{{- if ne $key (lower $key) }}
{{- fail (printf "builder.stepConfig: %q is Helm's spelling; Jobs takes snake_case (read_only, default_mode, config_map)" $key) }}
{{- end }}
{{- end }}
{{- range $source := list "secret" "config_map" "persistent_volume_claim" "empty_dir" }}
{{- range $key, $_ := (get $entry $source | default dict) }}
{{- if ne $key (lower $key) }}
{{- fail (printf "builder.stepConfig: %q is Helm's spelling; Jobs takes snake_case (read_only, default_mode, config_map)" $key) }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}
{{- /* Jobs takes exactly one source per volume, with the source's required key. An empty source ({}) still counts. */}}
{{- $sourceKey := dict "persistent_volume_claim" "claim_name" "empty_dir" "" "secret" "secret_name" "config_map" "name" }}
{{- range $volume := $stepConfig.additionalVolumes }}
{{- $sources := list }}
{{- range $source := keys $sourceKey | sortAlpha }}
{{- if kindIs "map" (get $volume $source) }}
{{- $sources = append $sources $source }}
{{- end }}
{{- end }}
{{- if ne (len $sources) 1 }}
{{- fail (printf "builder.stepConfig.additionalVolumes: %s needs exactly one of persistent_volume_claim, empty_dir, secret or config_map" $volume.name) }}
{{- end }}
{{- $source := first $sources }}
{{- with get $sourceKey $source }}
{{- if not (get (get $volume $source) .) }}
{{- fail (printf "builder.stepConfig.additionalVolumes: %s's %s needs %s" $volume.name $source .) }}
{{- end }}
{{- end }}
{{- end }}
{{- range $step := list "fetch" "control" "push" }}
- provider: cpu
  profile: {{ printf "build-%s" $step }}
  backend: kubernetes_job
  config:
    namespace: {{ include "nemo-helix.builder.namespace" $ | quote }}
    service_account_name: {{ include "nemo-helix.builder.serviceAccountName" (list $ $step) | quote }}
    launcher_image: {{ include "nhx-core.image" $ | quote }}
    # Deletes each finished step's Job and, once the job succeeds, its directory on the work volume. Nothing else does.
    cleanup_completed_jobs_immediately: true
    ttl_seconds_before_active: {{ $.Values.builder.ttlSecondsBeforeActive | int }}
    {{- with $.Values.builder.maxConcurrentBuilds }}
    # Jobs starts a step on this profile only while fewer than this many run on it, and queues the rest. Jobs counts
    # each profile apart, so only build steps count here: eval, customizer and other jobs run on other profiles.
    max_active_jobs: {{ . | int }}
    {{- end }}
    {{- with $stepConfig.env }}
    env:
      {{- range $name, $value := . }}
      {{- /* calculatedConfig runs the config through tpl: escape {{ so the value reaches Jobs as written, as volumes do. */}}
      {{ $name | quote }}: {{ toString $value | replace "{{" "{{`{{`}}" | quote }}
      {{- end }}
    {{- end }}
    storage:
      pvc_name: {{ include "nemo-helix.builder.workVolume" $ | quote }}
      volume_permissions_image: {{ $.Values.core.storage.volumePermissionsImage | quote }}
      {{- with $stepConfig.additionalVolumes }}
      additional_volumes: {{ toJson . | replace "{{" "{{`{{`}}" }}
      {{- end }}
      {{- with $stepConfig.additionalVolumeMounts }}
      additional_volume_mounts: {{ toJson . | replace "{{" "{{`{{`}}" }}
      {{- end }}
    pod_security_context: {{ $.Values.podSecurityContext | toJson }}
{{- end }}
{{- end }}
{{- end -}}
