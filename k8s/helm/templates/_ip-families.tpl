{{/*
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}

{{/* Empty settings intentionally omit both fields for backward-compatible upgrades.
Default the global map too: legacy releases using --reuse-values may not have it. */}}
{{- define "nemo-helix.serviceIpFamilies" -}}
{{- $global := .Values.global | default dict -}}
{{- with $global.ipFamilyPolicy }}
ipFamilyPolicy: {{ . }}
{{- end }}
{{- with $global.ipFamilies }}
ipFamilies:
{{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{- define "nemo-helix.ipv6Enabled" -}}
{{- $global := .Values.global | default dict -}}
{{- if or (has "IPv6" ($global.ipFamilies | default list)) (has ($global.ipFamilyPolicy | default "") (list "PreferDualStack" "RequireDualStack")) -}}true{{- end -}}
{{- end -}}

{{- define "nemo-helix.preferDualStack" -}}
{{- if eq ((.Values.global | default dict).ipFamilyPolicy | default "") "PreferDualStack" -}}true{{- end -}}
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
{{- $global := .Values.global | default dict -}}
{{- $families := $global.ipFamilies | default list -}}
{{- if has ($global.ipFamilyPolicy | default "") (list "PreferDualStack" "RequireDualStack") -}}ALL
{{- else if eq (len $families) 1 -}}
{{- ternary "V6_ONLY" "V4_ONLY" (eq (first $families) "IPv6") -}}
{{- else if include "nemo-helix.ipv6Enabled" . -}}ALL
{{- else -}}V4_ONLY
{{- end -}}
{{- end -}}
