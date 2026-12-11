{{/*
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}

{{/* Empty settings intentionally omit both fields for backward-compatible upgrades.
Legacy releases using --reuse-values may not have a networking map. */}}
{{- define "nemo-helix.serviceIpFamilies" -}}
{{- $networking := .Values.networking | default dict -}}
{{- with $networking.ipFamilyPolicy }}
ipFamilyPolicy: {{ . }}
{{- end }}
{{- with $networking.ipFamilies }}
ipFamilies:
{{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{- define "nemo-helix.ipv6Enabled" -}}
{{- $networking := .Values.networking | default dict -}}
{{- if or (has "IPv6" ($networking.ipFamilies | default list)) (has ($networking.ipFamilyPolicy | default "") (list "PreferDualStack" "RequireDualStack")) -}}true{{- end -}}
{{- end -}}

{{- define "nemo-helix.preferDualStack" -}}
{{- if eq ((.Values.networking | default dict).ipFamilyPolicy | default "") "PreferDualStack" -}}true{{- end -}}
{{- end -}}

{{/* Never silently downgrade an explicitly configured service.host. */}}
{{- define "nemo-helix.preferDualStackEnv" -}}
{{- if and (include "nemo-helix.preferDualStack" .) (not (dig "service" "host" "" (include "nemo-helix.calculatedConfig" . | fromYaml))) }}
- name: NHX_PREFER_DUAL_STACK
  value: "true"
{{- end -}}
{{- end -}}

{{- define "nemo-helix.networkBindHost" -}}
{{- ternary "::" "0.0.0.0" (not (empty (include "nemo-helix.ipv6Enabled" .))) -}}
{{- end -}}

{{- define "nemo-helix.dnsLookupFamily" -}}
{{- $networking := .Values.networking | default dict -}}
{{- $families := $networking.ipFamilies | default list -}}
{{- if has ($networking.ipFamilyPolicy | default "") (list "PreferDualStack" "RequireDualStack") -}}ALL
{{- else if eq (len $families) 1 -}}
{{- ternary "V6_ONLY" "V4_ONLY" (eq (first $families) "IPv6") -}}
{{- else if include "nemo-helix.ipv6Enabled" . -}}ALL
{{- else -}}V4_ONLY
{{- end -}}
{{- end -}}
