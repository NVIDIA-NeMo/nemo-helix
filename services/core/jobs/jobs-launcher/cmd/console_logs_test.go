// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"context"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	logspb "go.opentelemetry.io/proto/otlp/collector/logs/v1"
	logpb "go.opentelemetry.io/proto/otlp/logs/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/metadata"
	"google.golang.org/protobuf/proto"
)

type consoleLogRequest struct {
	path      string
	auth      string
	principal string
	payload   *logspb.ExportLogsServiceRequest
	err       error
}

func captureConsoleLogRequests(t *testing.T) (string, <-chan consoleLogRequest) {
	t.Helper()
	requests := make(chan consoleLogRequest, 8)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		payload := &logspb.ExportLogsServiceRequest{}
		if err == nil {
			err = proto.Unmarshal(body, payload)
		}
		requests <- consoleLogRequest{r.URL.Path, r.Header.Get("Authorization"), r.Header.Get("X-NHX-Principal-Id"), payload, err}
		w.Header().Set("Content-Type", "application/x-protobuf")
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(server.Close)
	return server.URL, requests
}

func receiveConsoleLogRequest(t *testing.T, requests <-chan consoleLogRequest) consoleLogRequest {
	t.Helper()
	select {
	case request := <-requests:
		if request.err != nil {
			t.Fatal(request.err)
		}
		return request
	default:
		t.Fatal("short task exited before flushing its records")
		return consoleLogRequest{}
	}
}

func setConsoleLogTestEnv(t *testing.T) {
	t.Helper()
	setTaskIOIdentity(t, "job-uid-test")
	t.Setenv(taskIOEndpointEnv, "")
	t.Setenv(workloadIdentityTokenFileEnv, "")
	t.Setenv("NHX_ACCESS_TOKEN_FILE", "")
	t.Setenv(otelExporterOTLPLogsHeadersEnv, "Authorization=Bearer%20third-party-token")
	t.Setenv(consoleLogsEndpointEnv, "")
	t.Setenv(consoleLogsInsecureEnv, "false")
	t.Setenv(consoleLogsProtocolEnv, "http/protobuf")
	t.Setenv(consoleLogsPodUIDEnv, "pod-test")
	t.Setenv(jobLogSourceEnv, "")
	previousLogger := slog.Default()
	t.Cleanup(func() { slog.SetDefault(previousLogger) })
}

func consoleLogRecords(payload *logspb.ExportLogsServiceRequest) map[string]*logpb.LogRecord {
	records := make(map[string]*logpb.LogRecord)
	for _, rs := range payload.GetResourceLogs() {
		for _, ss := range rs.GetScopeLogs() {
			for _, record := range ss.GetLogRecords() {
				records[record.GetBody().GetStringValue()] = record
			}
		}
	}
	return records
}

func TestCustomTaskDualLogExport(t *testing.T) {
	setConsoleLogTestEnv(t)
	collector, collected := captureConsoleLogRequests(t)
	files, stored := captureConsoleLogRequests(t)
	t.Setenv(consoleLogsEndpointEnv, collector+"/custom/v1/logs")
	t.Setenv(launcherOTLPLogsEndpointEnv, files+"/task/v1/logs")
	code, err := runExecWithStdin([]string{"sh", "-c", `
		test -z "${NHX_JOB_LOG_SOURCE+x}" && test -z "${NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT+x}" || exit 99
		printf 'hello from shell\n'
		sh -c 'printf "[WARN] child output" >&2'
		exit 17
	`})
	if code != 17 || err == nil {
		t.Fatalf("task exit = %d, error = %v; want exit 17", code, err)
	}
	request := receiveConsoleLogRequest(t, collected)
	legacy := receiveConsoleLogRequest(t, stored)
	if request.path != "/custom/v1/logs" || request.auth != "" || request.principal != "" {
		t.Fatalf("unexpected collector request path %q or forwarding of credentials", request.path)
	}
	if legacy.path != "/task/v1/logs" || legacy.auth != "" || legacy.principal != "service:jobs" {
		t.Fatalf("Task logs destination or platform authentication changed")
	}
	resources := request.payload.GetResourceLogs()
	if len(resources) != 1 {
		t.Fatalf("exported %d resources; want 1", len(resources))
	}
	attributes := map[string]string{}
	for _, attr := range resources[0].GetResource().GetAttributes() {
		attributes[attr.GetKey()] = attr.GetValue().GetStringValue()
	}
	wantAttrs := map[string]string{
		"service.name": consoleLogsService, "workspace": "workspace-test", "job": "job-uid-test",
		"job_attempt": "attempt-test", "job_step": "step-test", "job_task": "task-test", "k8s.pod.uid": "pod-test",
	}
	for key, want := range wantAttrs {
		if got := attributes[key]; got != want {
			t.Errorf("resource attribute %q = %q; want %q", key, got, want)
		}
	}
	actual := consoleLogRecords(request.payload)
	totalRecords := 0
	for _, scope := range resources[0].GetScopeLogs() {
		totalRecords += len(scope.GetLogRecords())
	}
	if totalRecords != 2 || len(actual) != 2 || len(collected) != 0 {
		t.Fatalf("exported %d records (%d distinct), %d additional batches; want one record per stream",
			totalRecords, len(actual), len(collected))
	}
	filesRecords := consoleLogRecords(legacy.payload)
	for _, expected := range []struct {
		body     string
		stream   string
		severity logpb.SeverityNumber
	}{
		{"hello from shell", "stdout", logpb.SeverityNumber_SEVERITY_NUMBER_INFO},
		{"[WARN] child output", "stderr", logpb.SeverityNumber_SEVERITY_NUMBER_WARN},
	} {
		if filesRecords[expected.body] == nil {
			t.Errorf("Task logs missing %q", expected.body)
		}
		record := actual[expected.body]
		if record == nil || record.GetSeverityNumber() != expected.severity {
			t.Errorf("console record %q missing or wrong severity: %v", expected.body, record)
		}
		var stream string
		for _, attr := range record.GetAttributes() {
			if attr.GetKey() == "log.iostream" {
				stream = attr.GetValue().GetStringValue()
			}
		}
		if stream != expected.stream {
			t.Errorf("record %q stream = %q; want %q", expected.body, stream, expected.stream)
		}
	}
}

func TestConsoleDoesNotUseWorkloadEndpoint(t *testing.T) {
	for _, endpoint := range []string{"", "http://"} {
		t.Run("endpoint="+endpoint, func(t *testing.T) {
			setConsoleLogTestEnv(t)
			collector, collected := captureConsoleLogRequests(t)
			files, stored := captureConsoleLogRequests(t)
			t.Setenv(consoleLogsEndpointEnv, endpoint)
			t.Setenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", collector+"/untrusted")
			t.Setenv(launcherOTLPLogsEndpointEnv, files+"/task/v1/logs")
			code, err := runExecWithStdin([]string{"sh", "-c", "printf 'task log\n'"})
			if code != 0 || err != nil {
				t.Fatalf("task exit = %d, error = %v", code, err)
			}
			if len(collected) != 0 {
				t.Fatal("launcher forwarded console to the workload-configured collector")
			}
			legacy := receiveConsoleLogRequest(t, stored)
			if consoleLogRecords(legacy.payload)["task log"] == nil {
				t.Fatal("Task logs missing the captured subprocess output")
			}
		})
	}
}

type grpcConsoleReceiver struct {
	logspb.UnimplementedLogsServiceServer
	requests chan consoleLogRequest
}

func (s *grpcConsoleReceiver) Export(ctx context.Context, payload *logspb.ExportLogsServiceRequest) (*logspb.ExportLogsServiceResponse, error) {
	request := consoleLogRequest{payload: payload}
	if auth := metadata.ValueFromIncomingContext(ctx, "authorization"); len(auth) > 0 {
		request.auth = auth[0]
	}
	s.requests <- request
	return &logspb.ExportLogsServiceResponse{}, nil
}

func TestCustomTaskConsoleExportsOverGRPC(t *testing.T) {
	setConsoleLogTestEnv(t)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer()
	receiver := &grpcConsoleReceiver{requests: make(chan consoleLogRequest, 8)}
	logspb.RegisterLogsServiceServer(server, receiver)
	go func() { _ = server.Serve(listener) }()
	t.Cleanup(server.Stop)
	t.Setenv(consoleLogsEndpointEnv, listener.Addr().String())
	t.Setenv(consoleLogsProtocolEnv, "grpc")
	t.Setenv(consoleLogsInsecureEnv, "true")
	t.Setenv(launcherOTLPLogsEndpointEnv, "")
	code, err := runExecWithStdin([]string{"sh", "-c", "printf 'grpc task'"})
	if code != 0 || err != nil {
		t.Fatalf("task exit = %d, error = %v", code, err)
	}
	request := receiveConsoleLogRequest(t, receiver.requests)
	if request.auth != "" || consoleLogRecords(request.payload)["grpc task"] == nil {
		t.Fatal("gRPC collector received workload credentials or missed the console record")
	}
}

func TestConsoleCollectorTimeoutDoesNotChangeTaskOutcome(t *testing.T) {
	setConsoleLogTestEnv(t)
	failed := make(chan struct{}, 4)
	collector := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		failed <- struct{}{}
		select {
		case <-r.Context().Done():
		case <-time.After(6 * time.Second):
		}
	}))
	t.Cleanup(collector.Close)
	files, stored := captureConsoleLogRequests(t)
	t.Setenv(consoleLogsEndpointEnv, collector.URL+"/v1/logs")
	t.Setenv(launcherOTLPLogsEndpointEnv, files+"/task/v1/logs")
	started := time.Now()
	code, err := runExecWithStdin([]string{"sh", "-c", "printf 'failure details' >&2; exit 5"})
	if duration := time.Since(started); duration > consoleLogsTimeout+2*time.Second {
		t.Errorf("collector failure delayed task exit by %v", duration)
	}
	if code != 5 || err == nil || len(failed) != 1 {
		t.Fatalf("exit = %d, error = %v, collector attempts = %d; want exit 5 with one collector attempt", code, err, len(failed))
	}
	if consoleLogRecords(receiveConsoleLogRequest(t, stored).payload)["failure details"] == nil {
		t.Fatal("unavailable console collector interrupted Helix Task logs")
	}
}

func TestConsoleCollectorDoesNotFollowRedirects(t *testing.T) {
	setConsoleLogTestEnv(t)
	var redirected atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		redirected.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(target.Close)
	collector := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+"/v1/logs", http.StatusTemporaryRedirect)
	}))
	t.Cleanup(collector.Close)
	t.Setenv(consoleLogsEndpointEnv, collector.URL+"/v1/logs")
	t.Setenv(launcherOTLPLogsEndpointEnv, "")
	code, err := runExecWithStdin([]string{"sh", "-c", "printf 'redirected console record'"})
	if code != 0 || err != nil || redirected.Load() != 0 {
		t.Fatalf("task exit = %d, error = %v, followed redirects = %d", code, err, redirected.Load())
	}
}
