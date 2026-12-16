// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploghttp"
	"go.opentelemetry.io/otel/log"
	sdklog "go.opentelemetry.io/otel/sdk/log"
	"go.opentelemetry.io/otel/sdk/resource"
)

const (
	taskIOEndpointEnv    = "NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT"
	taskIOServiceName    = "nhx-jobs-launcher-task-io"
	taskIOEventName      = "nhx.job.task.storage_write"
	taskIOSampleInterval = 15 * time.Second
	taskIOExportTimeout  = 3 * time.Second
	launcherProcIO       = "/proc/self/io"
)

type taskIOEvent struct {
	Event                 string  `json:"event"`
	Workspace             string  `json:"workspace"`
	JobID                 string  `json:"job_id"`
	Attempt               string  `json:"attempt"`
	Step                  string  `json:"step"`
	Task                  string  `json:"task"`
	IntervalStartUnixNano int64   `json:"interval_start_unix_nano"`
	WriteBytes            *uint64 `json:"write_bytes,omitempty"`
	Final                 bool    `json:"final"`
}

type taskIOTracker struct {
	emit          func(time.Time, taskIOEvent)
	read          func(string) (uint64, bool)
	openProcessIO func(int) (func() (uint64, bool), func())
	interval      time.Duration
	event         taskIOEvent
	baseline      uint64
	hasBase       bool
	reported      uint64
	since         time.Time
}

// The launcher can sample at task exit even when the task finishes before
// the first polling tick. Keep task accounting separate from authenticated Files log export.
func setupTaskIOTracker(ctx context.Context) (*taskIOTracker, func()) {
	endpoint := strings.TrimSpace(os.Getenv(taskIOEndpointEnv))
	task := os.Getenv(NEMO_JOB_TASK_ID_ENV)
	if endpoint == "" || task == "" {
		return nil, func() {}
	}

	exporter, err := otlploghttp.New(ctx,
		otlploghttp.WithEndpointURL(endpoint),
		otlploghttp.WithHTTPClient(&http.Client{Timeout: taskIOExportTimeout}),
		otlploghttp.WithHeaders(map[string]string{}),
		otlploghttp.WithRetry(otlploghttp.RetryConfig{Enabled: false}),
	)
	if err != nil {
		logger.Printf("Could not initialize task storage write telemetry")
		return nil, func() {}
	}
	provider := sdklog.NewLoggerProvider(
		sdklog.WithResource(resource.NewSchemaless(
			attribute.String("service.name", taskIOServiceName),
			attribute.String("k8s.pod.uid", task),
		)),
		sdklog.WithProcessor(sdklog.NewBatchProcessor(exporter,
			sdklog.WithExportTimeout(taskIOExportTimeout),
		)),
	)
	taskLogger := provider.Logger(name)
	tracker := newTaskIOTracker(func(at time.Time, event taskIOEvent) {
		body, err := json.Marshal(event)
		if err != nil {
			logger.Printf("Could not encode task storage write observation")
			return
		}
		var record log.Record
		record.SetTimestamp(at)
		record.SetEventName(taskIOEventName)
		record.SetSeverity(log.SeverityInfo)
		record.SetBody(attribute.StringValue(string(body)))
		taskLogger.Emit(context.Background(), record)
	}, readStorageWriteBytes, taskIOSampleInterval)
	return tracker, func() {
		shutdownCtx, cancel := context.WithTimeout(context.Background(), taskIOExportTimeout)
		defer cancel()
		if err := provider.Shutdown(shutdownCtx); err != nil {
			logger.Printf("Could not flush task storage write telemetry")
		}
	}
}

func newTaskIOTracker(emit func(time.Time, taskIOEvent), read func(string) (uint64, bool), interval time.Duration) *taskIOTracker {
	job := os.Getenv("NEMO_JOB_UID")
	if job == "" {
		job = os.Getenv(NEMO_JOB_ID_ENV)
	}
	return &taskIOTracker{
		emit:          emit,
		read:          read,
		openProcessIO: openTaskProcessIO,
		interval:      interval,
		event: taskIOEvent{
			Event:     taskIOEventName,
			Workspace: os.Getenv(NEMO_JOB_WORKSPACE),
			JobID:     job,
			Attempt:   os.Getenv(NEMO_JOB_ATTEMPT_ID_ENV),
			Step:      os.Getenv(NEMO_JOB_STEP_NAME_ENV),
			Task:      os.Getenv(NEMO_JOB_TASK_ID_ENV),
		},
	}
}

func readStorageWriteBytes(path string) (uint64, bool) {
	content, err := os.ReadFile(path)
	if err != nil {
		return 0, false
	}
	return parseStorageWriteBytes(content)
}

func parseStorageWriteBytes(content []byte) (uint64, bool) {
	for line := range strings.SplitSeq(string(content), "\n") {
		if value, ok := strings.CutPrefix(line, "write_bytes:"); ok {
			total, err := strconv.ParseUint(strings.TrimSpace(value), 10, 64)
			return total, err == nil
		}
	}
	return 0, false
}

func openTaskProcessIO(pid int) (func() (uint64, bool), func()) {
	file, err := os.Open("/proc/" + strconv.Itoa(pid) + "/io")
	if err != nil {
		return nil, nil
	}
	return func() (uint64, bool) {
		if _, err := file.Seek(0, io.SeekStart); err != nil {
			return 0, false
		}
		content, err := io.ReadAll(file)
		if err != nil {
			return 0, false
		}
		return parseStorageWriteBytes(content)
	}, func() { _ = file.Close() }
}

func (t *taskIOTracker) beforeStart() {
	t.baseline, t.hasBase = t.read(launcherProcIO)
	t.since = time.Now()
}

// A live process counter includes its own writes and the writes of children it
// has reaped. Open /proc once so the sampler stays bound to this process if the
// PID is reused after Wait.
func (t *taskIOTracker) startPolling(pid int) func() {
	read, closeProcessIO := t.openProcessIO(pid)
	if read == nil {
		return func() {}
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		defer closeProcessIO()
		ticker := time.NewTicker(t.interval)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if total, ok := read(); ok && total > t.reported {
					t.report(total, true, false)
				}
			}
		}
	}()
	return func() {
		cancel()
		<-done
	}
}

func (t *taskIOTracker) afterWait(reaped bool) {
	// Linux folds the reaped child's I/O into the launcher. Reading the
	// launcher after Wait captures commands that ended between samples.
	total, ok := t.read(launcherProcIO)
	if reaped && t.hasBase && ok && total >= t.baseline {
		total -= t.baseline
		t.report(total, total >= t.reported, true)
		return
	}
	t.report(0, false, true)
}

func (t *taskIOTracker) report(total uint64, available, final bool) {
	at := time.Now()
	event := t.event
	event.IntervalStartUnixNano = t.since.UnixNano()
	event.Final = final
	if available {
		delta := total - t.reported
		event.WriteBytes = &delta
		t.reported, t.since = total, at
	}
	t.emit(at, event)
}
