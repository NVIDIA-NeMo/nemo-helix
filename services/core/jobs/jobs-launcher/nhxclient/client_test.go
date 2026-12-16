// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package nhxclient

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

func TestSecretClient_GetSecret(t *testing.T) {
	testCases := []struct {
		name          string
		workspace     string
		secretName    string
		principal     *Principal
		statusCode    int
		responseBody  string
		expectError   bool
		errorContains string
		expectedData  string
		expectedID    string
	}{
		{
			name:         "success",
			workspace:    "workspace-123",
			secretName:   "my-secret",
			principal:    &Principal{ID: "test-principal"},
			statusCode:   http.StatusOK,
			responseBody: `{"id":"secret-abc","value":"mock-secret-data"}`,
			expectError:  false,
			expectedData: "mock-secret-data",
			expectedID:   "secret-abc",
		},
		{
			name:         "different_workspace_and_secret",
			workspace:    "ws-001",
			secretName:   "api-key",
			principal:    &Principal{ID: "test-principal"},
			statusCode:   http.StatusOK,
			responseBody: `{"id":null,"value":"secret-value"}`,
			expectError:  false,
			expectedData: "secret-value",
		},
		{
			name:         "production_workspace",
			workspace:    "production-workspace",
			secretName:   "database-password",
			principal:    &Principal{ID: "test-principal"},
			statusCode:   http.StatusOK,
			responseBody: `{"id":"db-pass-id","value":"db-pass-123"}`,
			expectError:  false,
			expectedData: "db-pass-123",
			expectedID:   "db-pass-id",
		},
		{
			// A missing ID is malformed; only an explicit null is the env-backed default NGC key's.
			name:          "missing_id",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"value":"v"}`,
			expectError:   true,
			errorContains: "secret response has no id",
		},
		{
			// Only the exact key "id" counts: Go would otherwise match "ID" case-insensitively.
			name:          "case_variant_id_only",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"ID":null,"value":"v"}`,
			expectError:   true,
			errorContains: "secret response has no id",
		},
		{
			name:         "case_variant_id_after_exact_id",
			workspace:    "ws",
			secretName:   "s",
			principal:    &Principal{ID: "test-principal"},
			statusCode:   http.StatusOK,
			responseBody: `{"id":"exact-id","ID":"other-id","Value":"other-value","value":"v"}`,
			expectedData: "v",
			expectedID:   "exact-id",
		},
		{
			name:          "case_variant_value_only",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","VALUE":"v"}`,
			expectError:   true,
			errorContains: "secret response has no string value",
		},
		{
			name:          "null_value",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","value":null}`,
			expectError:   true,
			errorContains: "secret response has no string value",
		},
		{
			// The Python runtime's json.loads refuses trailing data, so the launcher must too.
			name:          "trailing_json_value",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","value":"v"}{}`,
			expectError:   true,
			errorContains: "failed to decode secret response: malformed JSON",
		},
		{
			// The JSON syntax error would quote a byte of the body, which can be credential material.
			name:          "syntax_error_quotes_no_body_byte",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","value":Z}`,
			expectError:   true,
			errorContains: "failed to decode secret response: malformed JSON",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "id_lone_high_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"\ud800","value":"v"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "id_lone_low_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"\udc80","value":"v"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "id_embedded_high_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a\ud800b","value":"v"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "id_high_then_non_low_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"\ud800A","value":"v"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "id_reversed_pair_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"\udc80\ud800","value":"v"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "value_lone_high_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","value":"\ud800"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "value_lone_low_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","value":"\udc80"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "value_embedded_high_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","value":"a\ud800b"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "value_high_then_non_low_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","value":"\ud800A"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			// Go would decode it to U+FFFD and Python to a byte no UTF-8 encoder produces.
			name:          "value_reversed_pair_surrogate_escape",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":"a","value":"\udc80\ud800"}`,
			expectError:   true,
			errorContains: "lone UTF-16 surrogate",
		},
		{
			name:         "surrogate_pair",
			workspace:    "ws",
			secretName:   "s",
			principal:    &Principal{ID: "test-principal"},
			statusCode:   http.StatusOK,
			responseBody: `{"id":"a","value":"\ud83d\ude00"}`,
			expectedData: "\U0001f600",
			expectedID:   "a",
		},
		{
			name:         "escaped_backslash",
			workspace:    "ws",
			secretName:   "s",
			principal:    &Principal{ID: "test-principal"},
			statusCode:   http.StatusOK,
			responseBody: `{"id":"a","value":"\\ud800"}`,
			expectedData: "\\ud800",
			expectedID:   "a",
		},
		{
			// Python decodes the body as strict UTF-8; Go would otherwise substitute U+FFFD and go on.
			name:          "invalid_utf8_body",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  "{\"id\":\"a\",\"value\":\"\xff\"}",
			expectError:   true,
			errorContains: "failed to decode secret response",
		},
		{
			name:          "non_string_id",
			workspace:     "ws",
			secretName:    "s",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{"id":5,"value":"v"}`,
			expectError:   true,
			errorContains: "secret response id is not a string or null",
		},
		{
			name:          "not_found",
			workspace:     "workspace-123",
			secretName:    "nonexistent",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusNotFound,
			responseBody:  `{"error":"secret not found"}`,
			expectError:   true,
			errorContains: "failed to get secret: status code 404",
		},
		{
			name:          "server_error",
			workspace:     "workspace-123",
			secretName:    "my-secret",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusInternalServerError,
			responseBody:  `{"error":"internal server error"}`,
			expectError:   true,
			errorContains: "failed to get secret: status code 500",
		},
		{
			name:          "invalid_json",
			workspace:     "workspace-123",
			secretName:    "my-secret",
			principal:     &Principal{ID: "test-principal"},
			statusCode:    http.StatusOK,
			responseBody:  `{invalid json}`,
			expectError:   true,
			errorContains: "failed to decode secret response",
		},
		{
			name:         "nil_auth_context",
			workspace:    "workspace-123",
			secretName:   "my-secret",
			principal:    nil,
			statusCode:   http.StatusOK,
			responseBody: `{"id":"no-auth-id","value":"no-auth-data"}`,
			expectError:  false,
			expectedData: "no-auth-data",
			expectedID:   "no-auth-id",
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			expectedPath := fmt.Sprintf("/apis/secrets/v2/workspaces/%s/secrets/%s/access", tc.workspace, tc.secretName)

			mockServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				// Verify the request method
				if r.Method != "GET" {
					t.Errorf("Expected GET request, got %s", r.Method)
				}

				// Verify the URL path format
				if r.URL.Path != expectedPath {
					t.Errorf("Expected path %s, got %s", expectedPath, r.URL.Path)
				}

				// Verify the auth headers
				if tc.principal != nil && tc.principal.ID != "" {
					// Service-to-service auth: jobs service acts on behalf of the user
					if r.Header.Get("X-NHX-Principal-Id") != "service:jobs" {
						t.Errorf("Expected principal ID 'service:jobs', got '%s'", r.Header.Get("X-NHX-Principal-Id"))
					}
					if r.Header.Get("X-NHX-Principal-On-Behalf-Of") != tc.principal.ID {
						t.Errorf("Expected on-behalf-of '%s', got '%s'", tc.principal.ID, r.Header.Get("X-NHX-Principal-On-Behalf-Of"))
					}
				}

				// Return the mock response
				w.WriteHeader(tc.statusCode)
				fmt.Fprintln(w, tc.responseBody)
			}))
			defer mockServer.Close()

			client := NewSecretClient(mockServer.URL, tc.principal)
			secret, err := client.GetSecret(context.Background(), tc.workspace, tc.secretName)

			// Check error expectations
			if tc.expectError {
				if err == nil {
					t.Fatal("Expected error, got nil")
				}
				if !strings.Contains(err.Error(), tc.errorContains) {
					t.Errorf("Expected error containing '%s', got '%s'", tc.errorContains, err.Error())
				}
				return
			}

			// Check success expectations
			if err != nil {
				t.Fatalf("Expected no error, got %v", err)
			}

			if secret.Value != tc.expectedData {
				t.Errorf("Expected secret data '%s', got %s", tc.expectedData, secret.Value)
			}

			if (secret.ID == nil) != (tc.expectedID == "") || (secret.ID != nil && *secret.ID != tc.expectedID) {
				t.Errorf("Expected secret ID %q (empty for null), got %v", tc.expectedID, secret.ID)
			}

			if secret.Name != tc.secretName {
				t.Errorf("Expected secret name '%s', got %s", tc.secretName, secret.Name)
			}

			if secret.WorkspaceID != tc.workspace {
				t.Errorf("Expected workspace ID '%s', got %s", tc.workspace, secret.WorkspaceID)
			}
		})
	}
}

func TestSecretClient_GetSecretOverUDS(t *testing.T) {
	socketFile, err := os.CreateTemp("", "nhx-*.sock")
	if err != nil {
		t.Fatalf("failed to create temp socket path: %v", err)
	}
	socketPath := socketFile.Name()
	socketFile.Close()
	os.Remove(socketPath)
	listener, err := net.Listen("unix", socketPath)
	if err != nil {
		t.Fatalf("failed to listen on unix socket: %v", err)
	}

	server := &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/apis/secrets/v2/workspaces/default/secrets/api-key/access" {
				t.Errorf("unexpected path: %s", r.URL.Path)
				http.Error(w, "unexpected path", http.StatusNotFound)
				return
			}
			w.WriteHeader(http.StatusOK)
			fmt.Fprintln(w, `{"id":"uds-id","value":"secret-over-uds"}`)
		}),
	}
	defer server.Close()
	t.Cleanup(func() {
		if err := os.Remove(socketPath); err != nil && !os.IsNotExist(err) {
			t.Errorf("failed to remove unix socket path: %v", err)
		}
	})
	go func() {
		_ = server.Serve(listener)
	}()

	endpoint, err := ParseEndpoint("unix://" + socketPath)
	if err != nil {
		t.Fatalf("ParseEndpoint returned error: %v", err)
	}
	client := NewSecretClientForEndpoint(endpoint, &Principal{ID: "test-principal"})

	secret, err := client.GetSecret(context.Background(), "default", "api-key")
	if err != nil {
		t.Fatalf("expected no error, got %v", err)
	}
	if secret.Value != "secret-over-uds" {
		t.Fatalf("unexpected secret value: %s", secret.Value)
	}
}

func TestSecretClient_AuthHeaders(t *testing.T) {
	testCases := []struct {
		name                    string
		principal               *Principal
		expectedPrincipalID     string
		expectedOnBehalfOf      string
		expectedPrincipalEmail  string
		expectedPrincipalGroups string
	}{
		{
			name: "all_fields",
			principal: &Principal{
				ID:     "user-123",
				Email:  "test@example.com",
				Groups: []string{"group1", "group2"},
			},
			expectedPrincipalID:     "service:jobs",
			expectedOnBehalfOf:      "user-123",
			expectedPrincipalEmail:  "",
			expectedPrincipalGroups: "",
		},
		{
			name: "id_only",
			principal: &Principal{
				ID: "user-456",
			},
			expectedPrincipalID:     "service:jobs",
			expectedOnBehalfOf:      "user-456",
			expectedPrincipalEmail:  "",
			expectedPrincipalGroups: "",
		},
		{
			name:                    "nil_context",
			principal:               nil,
			expectedPrincipalID:     "",
			expectedOnBehalfOf:      "",
			expectedPrincipalEmail:  "",
			expectedPrincipalGroups: "",
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			mockServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				// Verify headers
				if r.Header.Get("X-NHX-Principal-Id") != tc.expectedPrincipalID {
					t.Errorf("Expected X-NHX-Principal-Id '%s', got '%s'", tc.expectedPrincipalID, r.Header.Get("X-NHX-Principal-Id"))
				}
				if r.Header.Get("X-NHX-Principal-On-Behalf-Of") != tc.expectedOnBehalfOf {
					t.Errorf("Expected X-NHX-Principal-On-Behalf-Of '%s', got '%s'", tc.expectedOnBehalfOf, r.Header.Get("X-NHX-Principal-On-Behalf-Of"))
				}
				if r.Header.Get("X-NHX-Principal-Email") != tc.expectedPrincipalEmail {
					t.Errorf("Expected X-NHX-Principal-Email '%s', got '%s'", tc.expectedPrincipalEmail, r.Header.Get("X-NHX-Principal-Email"))
				}
				if r.Header.Get("X-NHX-Principal-Groups") != tc.expectedPrincipalGroups {
					t.Errorf("Expected X-NHX-Principal-Groups '%s', got '%s'", tc.expectedPrincipalGroups, r.Header.Get("X-NHX-Principal-Groups"))
				}

				w.WriteHeader(http.StatusOK)
				fmt.Fprintln(w, `{"id":"test-id","value":"test"}`)
			}))
			defer mockServer.Close()

			client := NewSecretClient(mockServer.URL, tc.principal)
			_, _ = client.GetSecret(context.Background(), "ws", "secret")
		})
	}
}

func TestPrincipalFromEnv(t *testing.T) {
	testCases := []struct {
		name           string
		envValue       string
		expectNil      bool
		expectedID     string
		expectedEmail  string
		expectedGroups []string
	}{
		{
			name:           "all_fields",
			envValue:       `{"id":"user-123","email":"test@example.com","groups":["group1","group2","group3"]}`,
			expectNil:      false,
			expectedID:     "user-123",
			expectedEmail:  "test@example.com",
			expectedGroups: []string{"group1", "group2", "group3"},
		},
		{
			name:           "id_only",
			envValue:       `{"id":"user-456"}`,
			expectNil:      false,
			expectedID:     "user-456",
			expectedEmail:  "",
			expectedGroups: nil,
		},
		{
			name:      "empty_env_returns_nil",
			envValue:  "",
			expectNil: true,
		},
		{
			name:      "invalid_json_returns_nil",
			envValue:  `{invalid json}`,
			expectNil: true,
		},
		{
			name:      "missing_id_returns_nil",
			envValue:  `{"email":"test@example.com"}`,
			expectNil: true,
		},
		{
			name:      "empty_id_returns_nil",
			envValue:  `{"id":"","email":"test@example.com"}`,
			expectNil: true,
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			// Save and restore environment variable
			origValue, wasSet := os.LookupEnv("NHX_PRINCIPAL")
			defer func() {
				if wasSet {
					os.Setenv("NHX_PRINCIPAL", origValue)
				} else {
					os.Unsetenv("NHX_PRINCIPAL")
				}
			}()

			// Set environment variable for test
			if tc.envValue != "" {
				os.Setenv("NHX_PRINCIPAL", tc.envValue)
			} else {
				os.Unsetenv("NHX_PRINCIPAL")
			}

			ctx := PrincipalFromEnv()

			if tc.expectNil {
				if ctx != nil {
					t.Errorf("Expected nil, got %+v", ctx)
				}
				return
			}

			if ctx == nil {
				t.Fatal("Expected non-nil Principal")
			}

			if ctx.ID != tc.expectedID {
				t.Errorf("Expected ID '%s', got '%s'", tc.expectedID, ctx.ID)
			}

			if ctx.Email != tc.expectedEmail {
				t.Errorf("Expected Email '%s', got '%s'", tc.expectedEmail, ctx.Email)
			}

			if len(ctx.Groups) != len(tc.expectedGroups) {
				t.Errorf("Expected %d groups, got %d", len(tc.expectedGroups), len(ctx.Groups))
			} else {
				for i, expected := range tc.expectedGroups {
					if ctx.Groups[i] != expected {
						t.Errorf("Expected group[%d] '%s', got '%s'", i, expected, ctx.Groups[i])
					}
				}
			}
		})
	}
}

type failingBody struct{ err error }

func (b failingBody) Read([]byte) (int, error) { return 0, b.err }
func (failingBody) Close() error               { return nil }

type failingBodyTransport struct{ err error }

func (t failingBodyTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: http.StatusOK, Body: failingBody{t.err}, Header: http.Header{}, Request: req}, nil
}

// A body read error can quote what the server sent, such as a malformed chunked trailer line.
func TestSecretClient_GetSecretKeepsTheBodyReadErrorOutOfItsError(t *testing.T) {
	transport := failingBodyTransport{err: fmt.Errorf("malformed trailer line: CREDENTIAL-MARKER")}
	client := NewSecretClientWithHTTPClient("http://secrets.invalid", &Principal{ID: "p"}, &http.Client{Transport: transport})

	_, err := client.GetSecret(context.Background(), "ws", "s")

	if err == nil || strings.Contains(err.Error(), "CREDENTIAL-MARKER") {
		t.Fatalf("expected a fixed read error, got %v", err)
	}
}
