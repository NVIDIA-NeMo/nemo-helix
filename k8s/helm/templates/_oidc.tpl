{{/*
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}

{{/*
Whether an OIDC client requires Helix to sign user tokens.
*/}}
{{- define "nemo-helix.oidcUserTokenSigningEnabled" -}}
{{- $enabled := not (empty (get . "confidential_client")) -}}
{{- $profiles := prepend (default (list) (get . "clients")) (default (dict) (get . "public_client")) -}}
{{- range $profiles -}}
{{- if and (kindIs "map" .) (or (eq (get . "type" | toString) "confidential") (eq (dig "server_side_sessions" false . | toString | lower) "true") (eq (dig "token_exchange" false . | toString | lower) "true")) -}}
{{- $enabled = true -}}
{{- end -}}
{{- end -}}
{{- if $enabled -}}true{{- end -}}
{{- end -}}
