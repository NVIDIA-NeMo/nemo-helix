{{/*
SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}

{{- define "nemo-helix-authentik.envoyConfig" -}}
{{- $authentik := required "nemo-helix.authentikEnvoy is required" .Values.authentikEnvoy -}}
{{- $tlsMountPath := "" -}}
{{- range .Values.envoyProxy.extraVolumeMounts -}}
{{- if eq (index . "name") "workload-token-tls" -}}
{{- $tlsMountPath = index . "mountPath" -}}
{{- end -}}
{{- end -}}
{{- $tlsMountPath = required "nemo-helix.envoyProxy.extraVolumeMounts must include workload-token-tls" $tlsMountPath -}}
{{- $apiServiceName := include "nhx-api.api-servicename" . -}}
{{- $spoofHeaders := concat .Values.envoyProxy.trustedHeaders (list "x-nhx-authorized" "x-nhx-scopes") | uniq -}}
admin:
  address:
    socket_address:
      address: 0.0.0.0
      port_value: {{ .Values.envoyProxy.adminPort }}
static_resources:
  listeners:
    - name: listener_0
      address:
        socket_address:
          address: 0.0.0.0
          port_value: {{ .Values.envoyProxy.service.port }}
      filter_chains:
        - transport_socket:
            name: envoy.transport_sockets.tls
            typed_config:
              "@type": type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.DownstreamTlsContext
              common_tls_context:
                tls_certificates:
                  - certificate_chain:
                      filename: {{ printf "%s/tls.crt" $tlsMountPath | quote }}
                    private_key:
                      filename: {{ printf "%s/tls.key" $tlsMountPath | quote }}
          filters:
            - name: envoy.filters.network.http_connection_manager
              typed_config:
                "@type": type.googleapis.com/envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager
                stat_prefix: ingress_http
                # Normalize before route matching so encoded paths (/apis/auth/ext%2Dauthz)
                # cannot slip past the ext-authz prefix fence.
                normalize_path: true
                merge_slashes: true
                path_with_escaped_slashes_action: UNESCAPE_AND_REDIRECT
                route_config:
                  name: local_route
                  virtual_hosts:
                    - name: nemo
                      domains: ["*"]
                      routes:
                        - match:
                            prefix: "/.well-known/nemo-helix/"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            path: "/apis/auth/discovery"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            safe_regex:
                              regex: "^/apis/auth/v2/(login(/callback)?|authorize(/[^/]+)?|token|logout|session)$"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            path: "/apis/auth/authenticate"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            prefix: "/apis/auth/ext-authz"
                          direct_response:
                            status: 404
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                        - match:
                            path: "/apis/auth/plugin-jwks"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                        - match:
                            path: "/apis/auth/jwks"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            path: "/apis/auth/token"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            path: "/apis/plugins"
                            headers:
                              - name: ":method"
                                string_match:
                                  exact: GET
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            prefix: "/apis/"
                            headers:
                              - name: ":method"
                                string_match:
                                  exact: OPTIONS
                              - name: origin
                                present_match: true
                              - name: access-control-request-method
                                present_match: true
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            prefix: "/apis/"
                          route:
                            cluster: nemo
                            # Same as the chart's own route: Envoy's 15 s default would cut long and streamed requests.
                            timeout: {{ .Values.envoyProxy.timeouts.route | quote }}
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            path: "/health/gateway/ready"
                          direct_response:
                            status: 503
                            body:
                              inline_string: '{"status":"not_ready"}'
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                        - match:
                            prefix: "/health/"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            path: "/status"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            prefix: "/studio/"
                          route:
                            cluster: nemo
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                          request_headers_to_add:
                            - header:
                                key: x-forwarded-proto
                                value: https
                              append_action: OVERWRITE_IF_EXISTS_OR_ADD
                        - match:
                            prefix: "/"
                          route:
                            cluster: authentik
                          typed_per_filter_config:
                            envoy.filters.http.ext_authz:
                              "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute
                              disabled: true
                http_filters:
                  - name: envoy.filters.http.lua
                    typed_config:
                      "@type": type.googleapis.com/envoy.extensions.filters.http.lua.v3.Lua
                      inline_code: |
                        local function gateway_ready_http_call(request_handle, cluster, authority, path)
                          local ok, response_headers = pcall(function()
                            local headers, _ = request_handle:httpCall(
                              cluster,
                              {
                                [":method"] = "GET",
                                [":path"] = path,
                                [":authority"] = authority
                              },
                              "",
                              5000
                            )
                            return headers
                          end)
                          if not ok then
                            return false, "error"
                          end
                          if response_headers == nil then
                            return false, "missing"
                          end

                          local status = response_headers[":status"] or "missing"
                          return status == "200", status
                        end

                        function envoy_on_request(request_handle)
                          local headers = request_handle:headers()
{{- range $header := $spoofHeaders }}
                          headers:remove({{ $header | quote }})
{{- end }}

                          if headers:get(":path") ~= "/health/gateway/ready" then
                            return
                          end

                          local nemo_ready, nemo_status = gateway_ready_http_call(request_handle, "nemo", {{ $apiServiceName | quote }}, "/health/ready")
                          local authentik_ready, authentik_status = gateway_ready_http_call(request_handle, "authentik", {{ $authentik.serviceName | quote }}, "/application/o/nemo/.well-known/openid-configuration")
                          if nemo_ready and authentik_ready then
                            request_handle:respond({[":status"] = "200", ["content-type"] = "application/json"}, '{"status":"ready"}')
                            return
                          end

                          request_handle:respond(
                            {[":status"] = "503", ["content-type"] = "application/json"},
                            string.format('{"status":"not_ready","nemo":"%s","authentik":"%s"}', nemo_status, authentik_status)
                          )
                        end
                  - name: envoy.filters.http.ext_authz
                    typed_config:
                      "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthz
                      transport_api_version: V3
                      failure_mode_allow: false
                      status_on_error:
                        code: ServiceUnavailable
                      http_service:
                        server_uri:
                          uri: {{ printf "http://%s:%v" $apiServiceName .Values.api.service.port | quote }}
                          cluster: nemo
                          timeout: 5s
                        path_prefix: "/apis/auth/ext-authz"
                        authorization_request:
                          allowed_headers:
                            patterns:
                              - exact: cookie
                              - exact: x-source
                              - exact: origin
                              - exact: x-api-key
                        authorization_response:
                          allowed_upstream_headers:
                            patterns:
                              - exact: authorization
                              - exact: x-nhx-principal-id
                              - exact: x-nhx-actor-account-id
                              - exact: x-nhx-principal-email
                              - exact: x-nhx-principal-groups
                              - exact: x-nhx-actor-aliases
                              - exact: x-nhx-principal-on-behalf-of
                              - exact: x-nhx-subject-account-id
                              - exact: x-nhx-subject-aliases
                              - exact: x-nhx-principal-on-behalf-of-email
                              - exact: x-nhx-principal-on-behalf-of-groups
                              - exact: x-nhx-scopes
                          allowed_client_headers:
                            patterns:
                              - exact: content-type
                              - exact: www-authenticate
                  - name: envoy.filters.http.router
                    typed_config:
                      "@type": type.googleapis.com/envoy.extensions.filters.http.router.v3.Router
  clusters:
    - name: nemo
      connect_timeout: 5s
      type: LOGICAL_DNS
      # Envoy's default upstream HTTP idle timeout is 1h. Keep this below the
      # API keep-alive timeout so stale pooled API connections are retired
      # before the backend closes them.
      typed_extension_protocol_options:
        envoy.extensions.upstreams.http.v3.HttpProtocolOptions:
          "@type": type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions
          common_http_protocol_options:
            idle_timeout: {{ .Values.envoyProxy.timeouts.upstreamIdle | quote }}
          explicit_http_config:
            http_protocol_options: {}
      load_assignment:
        cluster_name: nemo
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    socket_address:
                      address: {{ $apiServiceName }}
                      port_value: {{ .Values.api.service.port }}
    - name: authentik
      connect_timeout: 5s
      type: LOGICAL_DNS
      load_assignment:
        cluster_name: authentik
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    socket_address:
                      address: {{ $authentik.serviceName }}
                      port_value: {{ $authentik.servicePort }}
{{- end -}}
