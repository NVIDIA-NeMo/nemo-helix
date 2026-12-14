{{/*
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}

{{- define "nemo-helix.authKeyHook" -}}
{{- $name := .name }}
{{- $kind := .kind }}
{{- with .root }}
{{- $annotations := dict "helm.sh/hook" "pre-install,pre-upgrade" "helm.sh/hook-weight" "-10" "helm.sh/hook-delete-policy" "before-hook-creation,hook-succeeded" }}
apiVersion: v1
kind: ServiceAccount
metadata:
  name: {{ $name }}
  annotations: {{- toYaml $annotations | nindent 4 }}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: {{ $name }}
  annotations: {{- toYaml $annotations | nindent 4 }}
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: [{{ $name | quote }}]
    verbs: ["get"]
  {{- if .Release.IsInstall }}
  - apiGroups: [""]
    resources: ["secrets"]
    verbs: ["create"]
  {{- end }}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: {{ $name }}
  annotations: {{- toYaml $annotations | nindent 4 }}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: {{ $name }}
subjects:
  - kind: ServiceAccount
    name: {{ $name }}
    namespace: {{ .Release.Namespace | quote }}
---
apiVersion: batch/v1
kind: Job
metadata:
  name: {{ $name }}
  annotations: {{- toYaml (mergeOverwrite (deepCopy $annotations) (dict "helm.sh/hook-weight" "-5")) | nindent 4 }}
spec:
  ttlSecondsAfterFinished: 300
  activeDeadlineSeconds: 120
  backoffLimit: 1
  template:
    metadata:
      labels:
        app.kubernetes.io/component: {{ $kind }}-keygen
        {{- include "nemo-helix.selectorLabels" . | nindent 8 }}
    spec:
      restartPolicy: Never
      serviceAccountName: {{ $name }}
      automountServiceAccountToken: true
      {{- with include "nemo-common.imagepullsecrets" . }}
      imagePullSecrets: {{- . | nindent 8 }}
      {{- end }}
      securityContext:
        {{- include "nemo-common.podSecurityContext" (dict "global" .Values.podSecurityContext "local" .Values.api.podSecurityContext "globalIds" true) | nindent 8 }}
      containers:
        - name: keygen
          image: {{ include "nhx-api.image" . | quote }}
          imagePullPolicy: {{ .Values.api.image.pullPolicy }}
          securityContext:
            {{- include "nemo-common.securityContext" (dict "global" .Values.securityContext "local" .Values.api.securityContext) | nindent 12 }}
          command: ["python", "-c"]
          args:
            - |
              {{- .Files.Get "files/auth_key.py" | nindent 14 }}
            - {{ .Release.Namespace | quote }}
            - {{ $name | quote }}
            - {{ ternary "install" "verify" .Release.IsInstall | quote }}
            - {{ $kind | quote }}
{{- end }}
{{- end }}
