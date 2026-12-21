// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"go.opentelemetry.io/contrib/bridges/otelslog"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploggrpc"
	"go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploghttp"
	"go.opentelemetry.io/otel/sdk/log"
	"go.opentelemetry.io/otel/sdk/resource"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/credentials/insecure"
)

const (
	consoleLogsEndpointEnv = "NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT"
	consoleLogsProtocolEnv = "NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL"
	consoleLogsInsecureEnv = "NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE"
	consoleLogsPodUIDEnv   = "NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID"
	jobLogSourceEnv        = "NHX_JOB_LOG_SOURCE"
	consoleLogsService     = "nhx-jobs-launcher-console"
	consoleLogsTimeout     = 3 * time.Second
	consoleLogsQueueSize   = 256
	consoleLogsBatchSize   = 64
)

// Capture console records separately from the authenticated Helix Task logs provider.
func setupConsoleLogs(ctx context.Context) (*slog.Logger, func()) {
	endpoint := strings.TrimSpace(os.Getenv(consoleLogsEndpointEnv))
	if endpoint == "" {
		return nil, func() {}
	}
	exporter, err := newConsoleLogExporter(ctx, endpoint)
	if err != nil {
		logger.Print("Could not initialize task console log export")
		return nil, func() {}
	}

	job := os.Getenv("NEMO_JOB_UID")
	if job == "" {
		job = os.Getenv(NEMO_JOB_ID_ENV)
	}
	attrs := []attribute.KeyValue{
		attribute.String("service.name", consoleLogsService),
		attribute.String("workspace", os.Getenv(NEMO_JOB_WORKSPACE)),
		attribute.String("job", job),
		attribute.String("job_attempt", os.Getenv(NEMO_JOB_ATTEMPT_ID_ENV)),
		attribute.String("job_step", os.Getenv(NEMO_JOB_STEP_NAME_ENV)),
		attribute.String("job_task", os.Getenv(NEMO_JOB_TASK_ID_ENV)),
	}
	if pod := os.Getenv(consoleLogsPodUIDEnv); pod != "" {
		attrs = append(attrs, attribute.String("k8s.pod.uid", pod))
	}
	provider := log.NewLoggerProvider(
		log.WithResource(resource.NewSchemaless(attrs...)),
		log.WithProcessor(log.NewBatchProcessor(exporter,
			log.WithExportInterval(time.Second),
			log.WithExportTimeout(consoleLogsTimeout),
			log.WithMaxQueueSize(consoleLogsQueueSize),
			log.WithExportMaxBatchSize(consoleLogsBatchSize),
		)),
	)
	return otelslog.NewLogger(name, otelslog.WithLoggerProvider(provider)), func() {
		shutdownCtx, cancel := context.WithTimeout(context.Background(), consoleLogsTimeout)
		defer cancel()
		if err := provider.Shutdown(shutdownCtx); err != nil {
			logger.Print("Could not flush task console logs")
		}
	}
}

func newConsoleLogExporter(ctx context.Context, endpoint string) (log.Exporter, error) {
	protocol := os.Getenv(consoleLogsProtocolEnv)
	target, err := url.Parse(endpoint)
	if protocol == "grpc" && !strings.Contains(endpoint, "://") {
		target, err = url.Parse("//" + endpoint)
	}
	if err != nil || target.Hostname() == "" || target.User != nil ||
		target.RawQuery != "" || target.ForceQuery || target.Fragment != "" {
		return nil, errors.New("invalid task console log endpoint")
	}

	switch protocol {
	case "http/protobuf":
		if target.Scheme != "http" && target.Scheme != "https" {
			return nil, errors.New("task console log HTTP export requires an HTTP or HTTPS URL")
		}
		client := &http.Client{
			Transport: &http.Transport{ForceAttemptHTTP2: true, IdleConnTimeout: 30 * time.Second},
			Timeout:   consoleLogsTimeout,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
		}
		return otlploghttp.New(ctx,
			otlploghttp.WithEndpointURL(target.String()),
			otlploghttp.WithHeaders(map[string]string{}),
			otlploghttp.WithTLSClientConfig(nil),
			otlploghttp.WithHTTPClient(client),
			otlploghttp.WithCompression(otlploghttp.NoCompression),
			otlploghttp.WithRetry(otlploghttp.RetryConfig{Enabled: false}),
		)
	case "grpc":
		if (target.Scheme != "" && target.Scheme != "http" && target.Scheme != "https") ||
			(target.Path != "" && target.Path != "/") {
			return nil, errors.New("task console log gRPC export requires a collector address")
		}
		transport := credentials.NewTLS(nil)
		if target.Scheme == "http" || (target.Scheme == "" && os.Getenv(consoleLogsInsecureEnv) == "true") {
			transport = insecure.NewCredentials()
		}
		return otlploggrpc.New(ctx,
			otlploggrpc.WithEndpoint(target.Host),
			otlploggrpc.WithHeaders(map[string]string{}),
			otlploggrpc.WithTLSCredentials(transport),
			otlploggrpc.WithDialOption(grpc.WithNoProxy(), grpc.WithDisableServiceConfig()),
			otlploggrpc.WithCompressor("none"),
			otlploggrpc.WithTimeout(consoleLogsTimeout),
			otlploggrpc.WithRetry(otlploggrpc.RetryConfig{Enabled: false}),
		)
	default:
		return nil, errors.New("unsupported task console log protocol")
	}
}
