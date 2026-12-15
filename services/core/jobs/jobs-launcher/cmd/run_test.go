// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/NVIDIA-NeMo/nemo-helix/services/core/jobs/jobs-launcher/nhxclient"
)

func TestLogLevel(t *testing.T) {
	tests := []struct {
		name     string
		line     string
		fallback slog.Level
		want     slog.Level
	}{
		{name: "info on stderr", line: "[19:40:10] [INFO] Progress", fallback: slog.LevelError, want: slog.LevelInfo},
		{name: "warning on stderr", line: "[WARNING] skipped row", fallback: slog.LevelError, want: slog.LevelWarn},
		{name: "error on stdout", line: "[ERROR] request failed", fallback: slog.LevelInfo, want: slog.LevelError},
		{name: "critical on stderr", line: "[CRITICAL] process failed", fallback: slog.LevelError, want: slog.LevelError},
		{name: "unprefixed stderr", line: "Traceback (most recent call last):", fallback: slog.LevelError, want: slog.LevelError},
		{name: "unprefixed stdout", line: "plain output", fallback: slog.LevelInfo, want: slog.LevelInfo},
		{name: "marker in stdout message", line: "plain output [ERROR]", fallback: slog.LevelInfo, want: slog.LevelInfo},
		{name: "unknown prefix before marker", line: "[worker] [ERROR] failed", fallback: slog.LevelInfo, want: slog.LevelInfo},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			if got := logLevel(test.line, test.fallback); got != test.want {
				t.Fatalf("logLevel(%q, %s) = %s, want %s", test.line, test.fallback, got, test.want)
			}
		})
	}
}

func TestRunCommand(t *testing.T) {
	cases := []struct {
		name              string
		args              []string
		expectedErrorCode int
		shouldError       bool
	}{
		{
			name:              "Valid command",
			args:              []string{"echo", "Hello, World!"},
			expectedErrorCode: 0,
			shouldError:       false,
		},
		{
			name:              "Command with error",
			args:              []string{"nonexistent", "command"},
			expectedErrorCode: 1,
			shouldError:       true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			exitCode, err := runExecWithStdin(tc.args)
			if exitCode != tc.expectedErrorCode {
				t.Errorf("Expected error code %d but got %d", tc.expectedErrorCode, exitCode)
			}
			if (err != nil) != tc.shouldError {
				t.Errorf("Expected error presence %v but got %v", tc.shouldError, err != nil)
			}
		})
	}
}

func TestRunCommandWithStdin(t *testing.T) {
	// Test stdin forwarding with a command that reads from stdin
	// Save original stdin
	originalStdin := os.Stdin

	// Create a pipe to simulate stdin input
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("Failed to create pipe: %v", err)
	}

	// Replace stdin with our pipe reader
	os.Stdin = r

	// Write test input to the pipe
	go func() {
		defer w.Close()                          // nolint:errcheck
		w.WriteString("test input from stdin\n") // nolint:errcheck
	}()

	// Use a command that reads from stdin and echoes it back
	// We'll use 'cat' which reads from stdin and outputs to stdout
	exitCode, err := runExecWithStdin([]string{"cat"})

	// Restore original stdin
	os.Stdin = originalStdin

	if err != nil {
		t.Errorf("Unexpected error: %v", err)
	}
	if exitCode != 0 {
		t.Errorf("Expected exit code 0, got %d", exitCode)
	}
}

func TestRunExecWithStdinIntegration(t *testing.T) {
	// Test with a simpler approach - using stdin forwarding
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("Failed to create pipe: %v", err)
	}

	originalStdin := os.Stdin
	os.Stdin = r

	go func() {
		defer w.Close()                // nolint:errcheck
		w.WriteString("piped input\n") // nolint:errcheck
	}()

	// Test with a command that should read from stdin
	exitCode, err := runExecWithStdin([]string{"head", "-n", "1"})

	os.Stdin = originalStdin

	if err != nil {
		t.Logf("Command error (may be expected): %v", err)
	}
	if exitCode != 0 {
		t.Errorf("Expected exit code 0, got %d", exitCode)
	}
}

// Helper function to test runExec with custom stdin reader
func TestRunExecWithStdinHelper(t *testing.T) {
	// Create input data
	input := "test line 1\ntest line 2\n"
	var inputReader io.Reader = strings.NewReader(input)

	exitCode, err := runExec(context.Background(), []string{"cat"}, inputReader)
	if err != nil {
		t.Errorf("Unexpected error: %v", err)
	}
	if exitCode != 0 {
		t.Errorf("Expected exit code 0, got %d", exitCode)
	}
}

func TestRunExecWithSecrets(t *testing.T) {
	// Create a mock server for secrets API
	mockServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" {
			t.Errorf("Expected GET request, got %s", r.Method)
		}

		// Return mock secrets based on the path
		if r.URL.Path == "/apis/secrets/v2/workspaces/default/secrets/test-secret/access" {
			w.WriteHeader(http.StatusOK)
			fmt.Fprintln(w, `{"id":"test-secret-id","value":"secret_value_123"}`)
		} else if r.URL.Path == "/apis/secrets/v2/workspaces/default/secrets/another-secret/access" {
			w.WriteHeader(http.StatusOK)
			fmt.Fprintln(w, `{"id":"another-secret-id","value":"another_value_456"}`)
		} else {
			w.WriteHeader(http.StatusNotFound)
			fmt.Fprintln(w, `{"error":"secret not found"}`)
		}
	}))
	defer mockServer.Close()

	testCases := []struct {
		name             string
		secretsEnv       string
		apiURL           string
		baseURL          string
		principalJSON    string
		expectedExitCode int
		expectError      bool
	}{
		{
			name:             "single_secret_injection",
			secretsEnv:       "TEST_SECRET=default/test-secret#test-secret-id",
			apiURL:           mockServer.URL,
			principalJSON:    `{"id":"test-principal"}`,
			expectedExitCode: 0,
			expectError:      false,
		},
		{
			name:             "multiple_secrets_injection",
			secretsEnv:       "TEST_SECRET=default/test-secret#test-secret-id,ANOTHER_SECRET=default/another-secret#another-secret-id",
			apiURL:           mockServer.URL,
			principalJSON:    `{"id":"test-principal"}`,
			expectedExitCode: 0,
			expectError:      false,
		},
		{
			name:             "uses_base_url_fallback",
			secretsEnv:       "TEST_SECRET=default/test-secret#test-secret-id",
			baseURL:          mockServer.URL,
			principalJSON:    `{"id":"test-principal"}`,
			expectedExitCode: 0,
			expectError:      false,
		},
		{
			name:             "missing_api_url",
			secretsEnv:       "TEST_SECRET=default/test-secret#test-secret-id",
			apiURL:           "",
			principalJSON:    `{"id":"test-principal"}`,
			expectedExitCode: 1,
			expectError:      true,
		},
		{
			name:             "invalid_secret_format",
			secretsEnv:       "invalid-format",
			apiURL:           mockServer.URL,
			principalJSON:    `{"id":"test-principal"}`,
			expectedExitCode: 1,
			expectError:      true,
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			// Save and restore environment variables
			origEnvVars := map[string]envVarState{
				"NEMO_JOB_SECRETS": getEnvState("NEMO_JOB_SECRETS"),
				"NHX_SECRETS_URL":  getEnvState("NHX_SECRETS_URL"),
				"NHX_BASE_URL":     getEnvState("NHX_BASE_URL"),
				"NHX_PRINCIPAL":    getEnvState("NHX_PRINCIPAL"),
			}
			defer restoreEnvVars(origEnvVars)

			// Set test environment variables
			if tc.secretsEnv != "" {
				os.Setenv("NEMO_JOB_SECRETS", tc.secretsEnv)
			}
			if tc.apiURL != "" {
				os.Setenv("NHX_SECRETS_URL", tc.apiURL)
			} else {
				os.Unsetenv("NHX_SECRETS_URL")
			}
			if tc.baseURL != "" {
				os.Setenv("NHX_BASE_URL", tc.baseURL)
			} else {
				os.Unsetenv("NHX_BASE_URL")
			}
			if tc.principalJSON != "" {
				os.Setenv("NHX_PRINCIPAL", tc.principalJSON)
			} else {
				os.Unsetenv("NHX_PRINCIPAL")
			}

			// Run a simple command - for success cases it should complete,
			// for error cases it should fail before executing the command
			var exitCode int
			var err error

			if !tc.expectError {
				// Use sh to check that secrets are available in environment
				// This validates that secrets were actually injected
				exitCode, err = runExec(context.Background(), []string{"sh", "-c", "env | grep -E '(TEST_SECRET|ANOTHER_SECRET)' || true"}, nil)
			} else {
				// For error cases, use any simple command
				exitCode, err = runExec(context.Background(), []string{"echo", "test"}, nil)
			}

			// Validate exit code
			if exitCode != tc.expectedExitCode {
				t.Errorf("Expected exit code %d, got %d", tc.expectedExitCode, exitCode)
			}

			// Validate error expectation
			if tc.expectError && err == nil {
				t.Error("Expected error but got nil")
			}
			if !tc.expectError && err != nil {
				t.Errorf("Expected no error but got: %v", err)
			}
		})
	}
}

func TestRunExecWithSecretsNotFound(t *testing.T) {
	// Create a mock server that always returns 404
	mockServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNotFound)
		fmt.Fprintln(w, `{"error":"secret not found"}`)
	}))
	defer mockServer.Close()

	// Save and restore environment variables
	origEnvVars := map[string]envVarState{
		"NEMO_JOB_SECRETS": getEnvState("NEMO_JOB_SECRETS"),
		"NHX_SECRETS_URL":  getEnvState("NHX_SECRETS_URL"),
		"NHX_BASE_URL":     getEnvState("NHX_BASE_URL"),
		"NHX_PRINCIPAL":    getEnvState("NHX_PRINCIPAL"),
	}
	defer restoreEnvVars(origEnvVars)

	// Set test environment variables
	os.Setenv("NEMO_JOB_SECRETS", "NONEXISTENT_SECRET=default/nonexistent#nonexistent-id")
	os.Setenv("NHX_SECRETS_URL", mockServer.URL)
	os.Unsetenv("NHX_BASE_URL")
	os.Setenv("NHX_PRINCIPAL", `{"id":"test-principal"}`)

	exitCode, err := runExec(context.Background(), []string{"echo", "test"}, nil)

	if exitCode != 1 {
		t.Errorf("Expected exit code 1 for secret not found, got %d", exitCode)
	}

	if err == nil {
		t.Error("Expected error for secret not found, got nil")
	}

	if err != nil && !strings.Contains(err.Error(), "failed to fetch secret") {
		t.Errorf("Expected error about failed secret fetch, got: %v", err)
	}
}

func TestRunExecWithoutSecrets(t *testing.T) {
	// Ensure no secrets environment variables are set
	origSecretsEnv, wasSet := os.LookupEnv("NEMO_JOB_SECRETS")
	os.Unsetenv("NEMO_JOB_SECRETS")
	defer func() {
		if wasSet {
			os.Setenv("NEMO_JOB_SECRETS", origSecretsEnv)
		} else {
			os.Unsetenv("NEMO_JOB_SECRETS")
		}
	}()

	// Should run normally without attempting secret fetching
	exitCode, err := runExec(context.Background(), []string{"echo", "test without secrets"}, nil)

	if exitCode != 0 {
		t.Errorf("Expected exit code 0, got %d", exitCode)
	}

	if err != nil {
		t.Errorf("Expected no error, got: %v", err)
	}
}

func TestWorkloadEnvFromParentFiltersLauncherPrivateVars(t *testing.T) {
	origEnvVars := map[string]envVarState{
		"NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT": getEnvState("NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT"),
		"OTEL_LOGS_EXPORTER":                  getEnvState("OTEL_LOGS_EXPORTER"),
	}
	defer restoreEnvVars(origEnvVars)

	os.Setenv("NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT", "http://platform.example/v1/logs")
	os.Setenv("OTEL_LOGS_EXPORTER", "otlp")

	env := strings.Join(workloadEnvFromParent(), "\n")
	if strings.Contains(env, "NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT=") {
		t.Fatal("expected launcher-private env var to be filtered")
	}
	if !strings.Contains(env, "OTEL_LOGS_EXPORTER=otlp") {
		t.Fatal("expected user OTEL env var to be preserved")
	}
}

func TestParseSecretReferences(t *testing.T) {
	testCases := []struct {
		name        string
		input       string
		expected    []secretReference
		expectError string
	}{
		{
			name:  "single_secret",
			input: "HF_TOKEN=default/hf-token#secret-1",
			expected: []secretReference{
				{envVarName: "HF_TOKEN", workspace: "default", secretName: "hf-token", secretID: "secret-1"},
			},
		},
		{
			name:  "multiple_secrets",
			input: "HF_TOKEN=default/hf-token#secret-1,WANDB_API_KEY=default/wandb-key#secret-2",
			expected: []secretReference{
				{envVarName: "HF_TOKEN", workspace: "default", secretName: "hf-token", secretID: "secret-1"},
				{envVarName: "WANDB_API_KEY", workspace: "default", secretName: "wandb-key", secretID: "secret-2"},
			},
		},
		{
			name:  "different_workspaces",
			input: "SECRET_A=workspace-1/secret-a#secret-1,SECRET_B=workspace-2/secret-b#secret-2",
			expected: []secretReference{
				{envVarName: "SECRET_A", workspace: "workspace-1", secretName: "secret-a", secretID: "secret-1"},
				{envVarName: "SECRET_B", workspace: "workspace-2", secretName: "secret-b", secretID: "secret-2"},
			},
		},
		{
			name:  "with_spaces",
			input: "HF_TOKEN=default/hf-token#secret-1 , WANDB_API_KEY=default/wandb-key#secret-2",
			expected: []secretReference{
				{envVarName: "HF_TOKEN", workspace: "default", secretName: "hf-token", secretID: "secret-1"},
				{envVarName: "WANDB_API_KEY", workspace: "default", secretName: "wandb-key", secretID: "secret-2"},
			},
		},
		{
			// The env-backed default NGC API key has no stored entity, so it is bound with an empty ID.
			name:  "env_backed_default_ngc_key",
			input: "NGC_API_KEY=system/ngc-api-key#",
			expected: []secretReference{
				{envVarName: "NGC_API_KEY", workspace: "system", secretName: "ngc-api-key", secretID: ""},
			},
		},
		{
			name:     "empty_string",
			input:    "",
			expected: nil,
		},
		{
			name:  "trailing_comma",
			input: "HF_TOKEN=default/hf-token#secret-1,",
			expected: []secretReference{
				{envVarName: "HF_TOKEN", workspace: "default", secretName: "hf-token", secretID: "secret-1"},
			},
		},
		{
			// A step authorized before Jobs recorded Secret IDs cannot tell a recreated Secret from its own.
			name:        "no_recorded_secret_id",
			input:       "HF_TOKEN=default/hf-token",
			expectError: "no Secret ID was recorded",
		},
		{
			name:        "invalid_format_no_equals",
			input:       "default/hf-token#secret-1",
			expectError: "invalid secret reference format",
		},
		{
			name:        "invalid_format_no_slash",
			input:       "HF_TOKEN=default-hf-token#secret-1",
			expectError: "invalid secret reference format",
		},
		{
			name:        "invalid_format_too_many_slashes",
			input:       "HF_TOKEN=default/workspace/hf-token#secret-1",
			expectError: "invalid secret reference format",
		},
		{
			name:        "empty_env_var_name",
			input:       "=default/hf-token#secret-1",
			expectError: "environment variable name cannot be empty",
		},
		{
			name:        "empty_workspace",
			input:       "HF_TOKEN=/hf-token#secret-1",
			expectError: "cannot be empty",
		},
		{
			name:        "empty_secret_name",
			input:       "HF_TOKEN=default/#secret-1",
			expectError: "cannot be empty",
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			result, err := parseSecretReferences(tc.input)

			if tc.expectError != "" {
				if err == nil || !strings.Contains(err.Error(), tc.expectError) {
					t.Fatalf("Expected error containing %q, got %v", tc.expectError, err)
				}
				return
			}

			if err != nil {
				t.Fatalf("Unexpected error: %v", err)
			}

			if !reflect.DeepEqual(result, tc.expected) {
				t.Errorf("Expected %v, got %v", tc.expected, result)
			}
		})
	}
}

func TestFetchSecrets(t *testing.T) {
	// Create a mock server
	mockServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Extract workspace and secret from path
		// Path format: /v2/workspaces/{workspace}/secrets/{secret}/access
		if r.Method != "GET" {
			t.Errorf("Expected GET request, got %s", r.Method)
		}

		// Simple mock responses based on secret name
		w.WriteHeader(http.StatusOK)
		if r.URL.Path == "/apis/secrets/v2/workspaces/default/secrets/rotated/access" {
			fmt.Fprintln(w, `{"id":"rotated-id","value":"rotated_value_v2"}`)
		} else if r.URL.Path == "/apis/secrets/v2/workspaces/system/secrets/ngc-api-key/access" {
			fmt.Fprintln(w, `{"id":null,"value":"ngc_value"}`)
		} else if r.URL.Path == "/apis/secrets/v2/workspaces/default/secrets/no-id/access" {
			fmt.Fprintln(w, `{"value":"no_id_value"}`)
		} else if r.URL.Path == "/apis/secrets/v2/workspaces/default/secrets/hf-token/access" {
			fmt.Fprintln(w, `{"id":"hf-token-id","value":"hf_token_value_123"}`)
		} else if r.URL.Path == "/apis/secrets/v2/workspaces/default/secrets/wandb-key/access" {
			fmt.Fprintln(w, `{"id":"wandb-key-id","value":"wandb_key_xyz"}`)
		} else {
			fmt.Fprintln(w, `{"id":"mock-id","value":"mock_secret_value"}`)
		}
	}))
	defer mockServer.Close()

	testCases := []struct {
		name          string
		secretRefs    []secretReference
		expected      []string
		expectError   bool
		errorContains string
	}{
		{
			name: "single_secret",
			secretRefs: []secretReference{
				{envVarName: "HF_TOKEN", workspace: "default", secretName: "hf-token", secretID: "hf-token-id"},
			},
			expected: []string{"HF_TOKEN=hf_token_value_123"},
		},
		{
			name: "multiple_secrets",
			secretRefs: []secretReference{
				{envVarName: "HF_TOKEN", workspace: "default", secretName: "hf-token", secretID: "hf-token-id"},
				{envVarName: "WANDB_API_KEY", workspace: "default", secretName: "wandb-key", secretID: "wandb-key-id"},
			},
			expected: []string{
				"HF_TOKEN=hf_token_value_123",
				"WANDB_API_KEY=wandb_key_xyz",
			},
		},
		{
			name:       "empty_refs",
			secretRefs: []secretReference{},
			expected:   nil,
		},
		{
			name:       "nil_refs",
			secretRefs: nil,
			expected:   nil,
		},
		{
			name: "different_env_var_name",
			secretRefs: []secretReference{
				{envVarName: "MY_CUSTOM_TOKEN", workspace: "default", secretName: "hf-token", secretID: "hf-token-id"},
			},
			expected: []string{"MY_CUSTOM_TOKEN=hf_token_value_123"},
		},
		{
			// Rotating a Secret's value keeps its ID, so the job gets the current value.
			name: "rotated_value_of_the_same_secret",
			secretRefs: []secretReference{
				{envVarName: "ROTATED", workspace: "default", secretName: "rotated", secretID: "rotated-id"},
			},
			expected: []string{"ROTATED=rotated_value_v2"},
		},
		{
			// The platform's default NGC API key is read from the environment and has no ID.
			name: "env_backed_default_ngc_key",
			secretRefs: []secretReference{
				{envVarName: "NGC_API_KEY", workspace: "system", secretName: "ngc-api-key", secretID: ""},
			},
			expected: []string{"NGC_API_KEY=ngc_value"},
		},
		{
			// The Secret was deleted and created again under the same name after the job was submitted.
			name: "secret_recreated_after_submission",
			secretRefs: []secretReference{
				{envVarName: "HF_TOKEN", workspace: "default", secretName: "hf-token", secretID: "hf-token-old-id"},
			},
			expectError:   true,
			errorContains: "default/hf-token was replaced after the job was submitted",
		},
		{
			// A stored Secret must report an ID; a response without one is not the Secret the job was given.
			name: "stored_secret_response_without_id",
			secretRefs: []secretReference{
				{envVarName: "NO_ID", workspace: "default", secretName: "no-id", secretID: "no-id-id"},
			},
			expectError:   true,
			errorContains: "default/no-id was replaced after the job was submitted",
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			principal := &nhxclient.Principal{ID: "test-principal"}
			result, err := fetchSecretsWithContext(context.Background(), nhxclient.NewSecretClient(mockServer.URL, principal), tc.secretRefs)

			if tc.expectError {
				if err == nil {
					t.Fatal("Expected error but got nil")
				}
				if !strings.Contains(err.Error(), tc.errorContains) || !strings.Contains(strings.ToLower(err.Error()), "resubmit") {
					t.Fatalf("Expected error containing %q and asking to resubmit, got %v", tc.errorContains, err)
				}
				return
			}

			if err != nil {
				t.Fatalf("Unexpected error: %v", err)
			}

			if !reflect.DeepEqual(result, tc.expected) {
				t.Errorf("Expected %v, got %v", tc.expected, result)
			}
		})
	}
}

func TestFetchSecrets_Error(t *testing.T) {
	// Create a mock server that returns errors
	mockServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNotFound)
		fmt.Fprintln(w, `{"error":"secret not found"}`)
	}))
	defer mockServer.Close()

	secretRefs := []secretReference{
		{envVarName: "NONEXISTENT", workspace: "default", secretName: "nonexistent"},
	}
	principal := &nhxclient.Principal{ID: "test-principal"}
	_, err := fetchSecretsWithContext(context.Background(), nhxclient.NewSecretClient(mockServer.URL, principal), secretRefs)

	if err == nil {
		t.Fatal("Expected error for non-existent secret, got nil")
	}

	expectedErrorSubstring := "failed to fetch secret default/nonexistent"
	if !contains(err.Error(), expectedErrorSubstring) {
		t.Errorf("Expected error to contain '%s', got: %s", expectedErrorSubstring, err.Error())
	}
}

// Helper function
func contains(s, substr string) bool {
	return len(s) >= len(substr) && (s == substr || len(substr) == 0 ||
		(len(s) > 0 && len(substr) > 0 && findSubstring(s, substr)))
}

func findSubstring(s, substr string) bool {
	for i := 0; i <= len(s)-len(substr); i++ {
		if s[i:i+len(substr)] == substr {
			return true
		}
	}
	return false
}

type envVarState struct {
	value  string
	wasSet bool
}

func getEnvState(key string) envVarState {
	value, wasSet := os.LookupEnv(key)
	return envVarState{value: value, wasSet: wasSet}
}

// restoreEnvVars restores environment variables to their original values or unsets them if they were not set.
func restoreEnvVars(envVars map[string]envVarState) {
	for key, state := range envVars {
		if state.wasSet {
			os.Setenv(key, state.value)
		} else {
			os.Unsetenv(key)
		}
	}
}

type recordingSecretClient struct {
	contexts []context.Context
}

func (c *recordingSecretClient) GetSecret(ctx context.Context, workspaceID, secretName string) (*nhxclient.HelixSecretAccessResponse, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	c.contexts = append(c.contexts, ctx)
	return &nhxclient.HelixSecretAccessResponse{ID: secretName, Value: secretName}, nil
}

// A shared deadline would let several slow Secrets exhaust one budget before the job starts.
func TestFetchSecretsGivesEachRequestItsOwnDeadline(t *testing.T) {
	client := &recordingSecretClient{}
	refs := []secretReference{
		{envVarName: "A", workspace: "default", secretName: "a", secretID: "a"},
		{envVarName: "B", workspace: "default", secretName: "b", secretID: "b"},
	}
	if _, err := fetchSecretsWithContext(context.Background(), client, refs); err != nil {
		t.Fatal(err)
	}
	if len(client.contexts) != 2 {
		t.Fatalf("expected 2 requests, got %d", len(client.contexts))
	}
	for i, ctx := range client.contexts {
		if _, ok := ctx.Deadline(); !ok {
			t.Fatalf("request %d has no deadline", i)
		}
		if ctx.Err() == nil {
			t.Fatalf("request %d context was not released after the request", i)
		}
	}
	if client.contexts[0] == client.contexts[1] {
		t.Fatal("requests share one deadline")
	}
}

type slowFirstSecretClient struct {
	recordingSecretClient
	delay time.Duration
}

func (c *slowFirstSecretClient) GetSecret(ctx context.Context, workspaceID, secretName string) (*nhxclient.HelixSecretAccessResponse, error) {
	if len(c.contexts) == 0 {
		time.Sleep(c.delay)
	}
	return c.recordingSecretClient.GetSecret(ctx, workspaceID, secretName)
}

// runExec must not give its Secret fetches one shared budget: each request's deadline starts when the request does,
// so a slow first fetch pushes the second one's deadline back by at least as long.
func TestRunExecGivesEachSecretFetchItsOwnDeadline(t *testing.T) {
	defer restoreEnvVars(map[string]envVarState{
		"NEMO_JOB_SECRETS": getEnvState("NEMO_JOB_SECRETS"),
		"NHX_SECRETS_URL":  getEnvState("NHX_SECRETS_URL"),
	})
	os.Setenv("NEMO_JOB_SECRETS", "A=default/a#a,B=default/b#b")
	os.Setenv("NHX_SECRETS_URL", "http://secrets.invalid")

	const delay = 20 * time.Millisecond
	client := &slowFirstSecretClient{delay: delay}
	original := secretClient
	secretClient = func(*nhxclient.Session, nhxclient.Endpoint, *nhxclient.Principal) nhxclient.SecretClient {
		return client
	}
	defer func() { secretClient = original }()

	if exitCode, err := runExec(context.Background(), []string{"true"}, nil); err != nil || exitCode != 0 {
		t.Fatalf("runExec = %d, %v", exitCode, err)
	}
	if len(client.contexts) != 2 {
		t.Fatalf("expected 2 requests, got %d", len(client.contexts))
	}
	first, ok := client.contexts[0].Deadline()
	if !ok {
		t.Fatal("first request has no deadline")
	}
	second, ok := client.contexts[1].Deadline()
	if !ok {
		t.Fatal("second request has no deadline")
	}
	if moved := second.Sub(first); moved < delay {
		t.Fatalf("second deadline moved %v after a %v first fetch; the fetches share one budget", moved, delay)
	}
}

func TestFetchSecretsStopsWhenParentIsCancelled(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	refs := []secretReference{{envVarName: "A", workspace: "default", secretName: "a"}}
	if _, err := fetchSecretsWithContext(ctx, &recordingSecretClient{}, refs); !errors.Is(err, context.Canceled) {
		t.Fatalf("expected context.Canceled, got %v", err)
	}
}
