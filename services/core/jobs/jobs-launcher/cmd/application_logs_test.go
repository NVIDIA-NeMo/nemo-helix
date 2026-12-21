// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestLaunchedTaskUsesImageApplicationLogConfiguration(t *testing.T) {
	const launcherEnv = "NHX_JOB_LAUNCHER_APPLICATION_LOG_ENV"
	defaults := map[string]string{
		"OTEL_LOGS_EXPORTER":               "otlp",
		"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://platform-collector.example/v1/logs",
		"OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf",
		"OTEL_EXPORTER_OTLP_LOGS_INSECURE": "false",
	}
	signals := map[string]string{
		"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "https://image-metrics.example/v1/metrics",
		"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT":  "https://image-traces.example/v1/traces",
	}
	encoded, err := json.Marshal(defaults)
	if err != nil {
		t.Fatal(err)
	}
	// Isolate the test from settings in the environment that runs the Go suite.
	for _, pair := range os.Environ() {
		key, _, _ := strings.Cut(pair, "=")
		if key == "OTEL_LOGS_EXPORTER" || strings.HasPrefix(key, "OTEL_EXPORTER_OTLP_") ||
			strings.HasPrefix(key, "OTEL_PYTHON_EXPORTER_OTLP_") {
			t.Setenv(key, "")
			if err := os.Unsetenv(key); err != nil {
				t.Fatal(err)
			}
		}
	}
	t.Setenv(launcherEnv, string(encoded))
	t.Setenv("NEMO_JOB_SECRETS", "")
	t.Setenv(consoleLogsEndpointEnv, "")
	for key, value := range signals {
		t.Setenv(key, value)
	}

	tests := []struct {
		name       string
		image      map[string]string
		useDefault bool
	}{
		{name: "inherits defaults with traces and metrics only", useDefault: true},
		{name: "image logs endpoint", image: map[string]string{
			"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://image-collector.example/v1/logs",
		}},
		{name: "image logs authorization header alone", image: map[string]string{
			"OTEL_EXPORTER_OTLP_LOGS_HEADERS": "authorization=synthetic-image-log-header",
		}},
		{name: "image common authorization header alone", image: map[string]string{
			"OTEL_EXPORTER_OTLP_HEADERS": "authorization=synthetic-image-common-header",
		}},
		{name: "image Python credential provider", image: map[string]string{
			"OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER": "image-provider",
		}},
		{name: "image opts out", image: map[string]string{"OTEL_LOGS_EXPORTER": "none"}},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			for key, value := range test.image {
				t.Setenv(key, value)
			}
			// Record only the synthetic test variables from the actual child process.
			output := filepath.Join(t.TempDir(), "app-otel-env")
			command := []string{"/bin/sh", "-c", `
				output=$1
				shift
				for key do
					if value=$(printenv "$key"); then
						printf '%s=%s\n' "$key" "$value"
					fi
				done > "$output"
			`, "task", output, launcherEnv,
				"OTEL_LOGS_EXPORTER", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
				"OTEL_EXPORTER_OTLP_LOGS_INSECURE", "OTEL_EXPORTER_OTLP_LOGS_HEADERS", "OTEL_EXPORTER_OTLP_HEADERS",
				"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
				"OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER"}
			if code, err := runTask(t.Context(), command, nil, nil); err != nil || code != 0 {
				t.Fatalf("task exit = %d, error = %v", code, err)
			}

			snapshot, err := os.ReadFile(output)
			if err != nil {
				t.Fatal(err)
			}
			got := make(map[string]string)
			for _, line := range strings.Split(strings.TrimSuffix(string(snapshot), "\n"), "\n") {
				key, value, _ := strings.Cut(line, "=")
				got[key] = value
			}
			want := maps.Clone(signals)
			if test.useDefault {
				maps.Copy(want, defaults)
			}
			maps.Copy(want, test.image)
			if !maps.Equal(got, want) {
				t.Errorf("launched task environment = %q, want %q", got, want)
			}
		})
	}
}
