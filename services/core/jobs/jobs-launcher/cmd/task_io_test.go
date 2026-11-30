// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"sync"
	"testing"
	"time"

	logspb "go.opentelemetry.io/proto/otlp/collector/logs/v1"
	"google.golang.org/protobuf/proto"
)

func TestReadStorageWriteBytes(t *testing.T) {
	tests := []struct {
		name string
		proc string
		want uint64
		ok   bool
	}{
		{
			name: "uses only storage writes",
			proc: "wchar: 12000\ncancelled_write_bytes: 4096\nwrite_bytes: 8192\nread_bytes: 16384\n",
			want: 8192,
			ok:   true,
		},
		{name: "measured zero", proc: "write_bytes: 0\n", ok: true},
		{name: "missing counter", proc: "wchar: 17\ncancelled_write_bytes: 5\n"},
		{name: "malformed counter", proc: "write_bytes: unavailable\n"},
		{name: "negative counter", proc: "write_bytes: -1\n"},
		{name: "missing proc file"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "io")
			if tt.proc != "" {
				if err := os.WriteFile(path, []byte(tt.proc), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			value, ok := readStorageWriteBytes(path)
			if value != tt.want || ok != tt.ok {
				t.Fatalf("storage write counter = (%d, %t), want (%d, %t)", value, ok, tt.want, tt.ok)
			}
		})
	}
}

func setTaskIOIdentity(t *testing.T, jobUID string) {
	t.Helper()
	t.Setenv("NEMO_JOB_WORKSPACE", "workspace-test")
	t.Setenv("NEMO_JOB_ID", "job-name-test")
	t.Setenv("NEMO_JOB_UID", jobUID)
	t.Setenv("NEMO_JOB_ATTEMPT_ID", "attempt-test")
	t.Setenv("NEMO_JOB_STEP", "step-test")
	t.Setenv("NEMO_JOB_TASK", "task-test")
	t.Setenv("NEMO_JOB_SECRETS", "")
}

func TestShortTaskFlushesStorageObservationToCollector(t *testing.T) {
	setTaskIOIdentity(t, "job-uid-test")
	type request struct {
		path         string
		workloadAuth string
		body         []byte
		err          error
	}
	received := make(chan request, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		received <- request{r.URL.Path, r.Header.Get("Authorization"), body, err}
		w.Header().Set("Content-Type", "application/x-protobuf")
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()
	t.Setenv(taskIOEndpointEnv, server.URL+"/v1/logs")
	t.Setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=example-workload-token")
	tracker, shutdown := setupTaskIOTracker(t.Context())
	if tracker == nil {
		t.Fatal("configured collector did not enable task telemetry")
	}
	total := uint64(0)
	tracker.read = func(string) (uint64, bool) {
		count := total
		total += 4096
		return count, true
	}
	code, err := runTask(t.Context(), []string{"sh", "-c", "exit 0"}, nil, tracker)
	shutdown()
	if code != 0 || err != nil {
		t.Fatalf("short task exited with code %d and error %v", code, err)
	}
	var got request
	select {
	case got = <-received:
	default:
		t.Fatal("final record did not reach the collector by shutdown")
	}
	if got.path != "/v1/logs" || got.workloadAuth != "" || got.err != nil {
		t.Fatalf("unexpected collector request path %q, workload header present=%t, error %v", got.path, got.workloadAuth != "", got.err)
	}
	var payload logspb.ExportLogsServiceRequest
	if err := proto.Unmarshal(got.body, &payload); err != nil {
		t.Fatal(err)
	}
	resources := payload.GetResourceLogs()
	if len(resources) != 1 || len(resources[0].GetScopeLogs()) != 1 || len(resources[0].GetScopeLogs()[0].GetLogRecords()) != 1 {
		t.Fatalf("expected a single exported task log, got %v", &payload)
	}
	record := resources[0].GetScopeLogs()[0].GetLogRecords()[0]
	var event taskIOEvent
	if err := json.Unmarshal([]byte(record.GetBody().GetStringValue()), &event); err != nil {
		t.Fatal(err)
	}
	if event.Event != taskIOEventName || event.JobID != "job-uid-test" || !event.Final || event.WriteBytes == nil || *event.WriteBytes != 4096 {
		t.Fatalf("unexpected encoded final observation %+v", event)
	}
}

func TestRunTaskEmitsFinalStorageWritesForShortProcesses(t *testing.T) {
	tests := []struct {
		name       string
		jobUID     string
		exitCode   int
		before     uint64
		after      uint64
		afterKnown bool
		want       string
	}{
		{name: "successful process", jobUID: "job-uid-test", before: 100, after: 108, afterKnown: true, want: "8"},
		{name: "nonzero exit still reports writes", exitCode: 17, before: 20, after: 32, afterKnown: true, want: "12"},
		{name: "observed zero", before: 20, after: 20, afterKnown: true, want: "0"},
		{name: "missing final accounting"},
		{name: "decreasing counter is not a valid delta", before: 80, after: 40, afterKnown: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			setTaskIOIdentity(t, tt.jobUID)
			type observation struct {
				at    time.Time
				event taskIOEvent
			}
			observations := []observation{}
			var selfReads int
			tracker := newTaskIOTracker(func(at time.Time, event taskIOEvent) {
				observations = append(observations, observation{at: at, event: event})
			}, func(path string) (uint64, bool) {
				if path != "/proc/self/io" {
					return 0, false
				}
				selfReads++
				if selfReads == 1 {
					return tt.before, true
				}
				return tt.after, tt.afterKnown
			}, time.Hour)
			exitCode, err := runTask(t.Context(), []string{"sh", "-c", "exit " + strconv.Itoa(tt.exitCode)}, nil, tracker)
			if exitCode != tt.exitCode {
				t.Fatalf("task exit = %d, want %d (error: %v)", exitCode, tt.exitCode, err)
			}
			if tt.exitCode == 0 && err != nil {
				t.Fatalf("successful task returned an error: %v", err)
			}
			var exitError *exec.ExitError
			if tt.exitCode != 0 && !errors.As(err, &exitError) {
				t.Fatalf("task error = %v, want subprocess exit error", err)
			}
			if len(observations) != 1 || !observations[0].event.Final {
				t.Fatalf("expected one final observation, got %+v", observations)
			}
			got := observations[0]
			if got.event.IntervalStartUnixNano <= 0 || got.event.IntervalStartUnixNano > got.at.UnixNano() {
				t.Fatalf("invalid write interval %d–%d", got.event.IntervalStartUnixNano, got.at.UnixNano())
			}
			body, err := json.Marshal(got.event)
			if err != nil {
				t.Fatal(err)
			}
			var wire map[string]json.RawMessage
			if err := json.Unmarshal(body, &wire); err != nil {
				t.Fatal(err)
			}
			if string(wire["event"]) != `"nhx.job.task.storage_write"` {
				t.Fatalf("terminal record lacks the expected storage-write event name: %s", body)
			}
			if string(wire["write_bytes"]) != tt.want {
				t.Fatalf("write_bytes = %q, want %q in %s", wire["write_bytes"], tt.want, body)
			}
			wantID := tt.jobUID
			if wantID == "" {
				wantID = "job-name-test"
			}
			for key, value := range map[string]string{
				"workspace": "workspace-test",
				"job_id":    wantID,
				"attempt":   "attempt-test",
				"step":      "step-test",
				"task":      "task-test",
			} {
				if string(wire[key]) != strconv.Quote(value) {
					t.Fatalf("event %s = %s, want %q", key, wire[key], value)
				}
			}
			if string(wire["final"]) != "true" || string(wire["interval_start_unix_nano"]) != strconv.FormatInt(got.event.IntervalStartUnixNano, 10) {
				t.Fatalf("terminal record lacks expected final flag and start: %s", body)
			}
		})
	}
}

func TestRunTaskPublishesOnlyNewWritesAcrossPollsAndExit(t *testing.T) {
	setTaskIOIdentity(t, "job-uid-test")
	stdin, release, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = stdin.Close() })
	finishTask := sync.OnceFunc(func() { _ = release.Close() })
	defer finishTask()

	var mu sync.Mutex
	var observations []taskIOEvent
	var readPaths []string
	var selfReads, childReads int
	read := func(path string) (uint64, bool) {
		mu.Lock()
		defer mu.Unlock()
		readPaths = append(readPaths, path)
		if path == "/proc/self/io" {
			selfReads++
			if selfReads == 1 {
				return 100, true
			}
			return 200, true
		}
		childReads++
		if childReads <= 2 {
			return 20, true
		}
		return 70, true
	}
	var nonzeroIntervals int
	tracker := newTaskIOTracker(func(_ time.Time, event taskIOEvent) {
		mu.Lock()
		defer mu.Unlock()
		observations = append(observations, event)
		if !event.Final && event.WriteBytes != nil && *event.WriteBytes > 0 {
			nonzeroIntervals++
			if nonzeroIntervals == 2 {
				finishTask()
			}
		}
	}, read, time.Millisecond)
	tracker.openProcessIO = func(pid int) (func() (uint64, bool), func()) {
		path := "/proc/" + strconv.Itoa(pid) + "/io"
		return func() (uint64, bool) { return read(path) }, func() {}
	}

	var exitCode int
	var runErr error
	done := make(chan struct{})
	go func() {
		defer close(done)
		// The pipes can close while the task is still running and writing to storage.
		command := []string{"sh", "-c", "exec 1>&- 2>&-; read -r input; exit 0"}
		exitCode, runErr = runTask(t.Context(), command, stdin, tracker)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("task did not publish and finish after two progress observations")
	}
	if exitCode != 0 || runErr != nil {
		t.Fatalf("task exit = %d, error = %v", exitCode, runErr)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(observations) != 3 {
		t.Fatalf("got %d observations, want two changed polls and one terminal observation", len(observations))
	}
	for i, want := range []uint64{20, 50, 30} {
		got := observations[i]
		if got.WriteBytes == nil || *got.WriteBytes != want || got.Final != (i == len(observations)-1) {
			t.Fatalf("observation %d = %+v, want write_bytes=%d and final=%t", i, got, want, i == len(observations)-1)
		}
		if got.Event != observations[0].Event {
			t.Fatalf("observation %d event = %q, want %q", i, got.Event, observations[0].Event)
		}
	}
	if len(readPaths) < 5 || readPaths[0] != "/proc/self/io" || readPaths[len(readPaths)-1] != "/proc/self/io" {
		t.Fatalf("expected launcher snapshots bracketing child snapshots, got %v", readPaths)
	}
	for _, path := range readPaths[1 : len(readPaths)-1] {
		parent := filepath.Dir(path)
		pid, err := strconv.Atoi(filepath.Base(parent))
		if filepath.Dir(parent) != "/proc" || filepath.Base(path) != "io" || err != nil || pid <= 0 {
			t.Fatalf("expected proc I/O for one running child, got %q", path)
		}
		if path != readPaths[1] {
			t.Fatalf("child accounting path changed from %q to %q", readPaths[1], path)
		}
	}
}

func TestRunTaskStartFailureDoesNotReportStorageWrites(t *testing.T) {
	setTaskIOIdentity(t, "job-uid-test")
	var observations []taskIOEvent
	tracker := newTaskIOTracker(func(_ time.Time, event taskIOEvent) {
		observations = append(observations, event)
	}, func(string) (uint64, bool) {
		return 10, true
	}, time.Hour)
	exitCode, err := runTask(t.Context(), []string{filepath.Join(t.TempDir(), "missing-executable")}, nil, tracker)
	if exitCode != 1 || !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("launch exit = %d, error = %v, want exit 1 with missing executable", exitCode, err)
	}
	if len(observations) != 0 {
		t.Fatalf("task that never started emitted storage writes: %+v", observations)
	}
}
