// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/NVIDIA-NeMo/nemo-helix/services/core/jobs/jobs-launcher/nhxclient"
	"github.com/spf13/cobra"
)

const secretFetchTimeout = 30 * time.Second

const applicationLogEnv = "NHX_JOB_LAUNCHER_APPLICATION_LOG_ENV"

// secretClient is the client runExec fetches the job's Secrets with; tests replace it.
var secretClient = func(session *nhxclient.Session, endpoint nhxclient.Endpoint, principal *nhxclient.Principal) nhxclient.SecretClient {
	return session.SecretClient(endpoint, principal)
}

// fetchStepConfig makes the launcher download the step config from the jobs API
// before starting the workload. Runtimes with no way to place a file in the
// container before it starts (OpenShell) set it instead of pre-writing the file.
var fetchStepConfig bool

var runCmd = &cobra.Command{
	Use:   "run <command> [args...]",
	Short: "Run a subprocess and tail its logs",
	Args:  cobra.MinimumNArgs(1),
	Run: func(cmd *cobra.Command, args []string) {
		exitCode, err := runExecWithStdin(args)
		if err != nil {
			logger.Printf("Error: %v\n", err)
		}
		// Stash exit code instead of calling os.Exit here. os.Exit skips
		// deferred functions, including the OTEL shutdown in runExecWithStdin
		// that flushes remaining log batches. Execute() calls os.Exit after
		// cobra returns and all defers have run.
		launcherExitCode = exitCode
	},
}

// launcherExitCode holds the subprocess exit code. Set by the run command,
// read by Execute() to exit after defers (including OTEL shutdown) complete.
var launcherExitCode int

func init() {
	runCmd.Flags().BoolVar(
		&fetchStepConfig,
		"fetch-step-config",
		false,
		"Fetch the step config from the jobs API and write it to NEMO_JOB_STEP_CONFIG_FILE_PATH before starting the command",
	)
	rootCmd.AddCommand(runCmd)
}

// writeStepConfigFromAPI fetches this job step's config and writes it where the
// workload expects it. The step is identified by the NEMO_JOB_* env vars the
// jobs controller sets on every job.
func writeStepConfigFromAPI(ctx context.Context) error {
	required := map[string]string{}
	for _, name := range []string{"NEMO_JOB_WORKSPACE", "NEMO_JOB_ID", "NEMO_JOB_STEP", "NEMO_JOB_STEP_CONFIG_FILE_PATH"} {
		value := os.Getenv(name)
		if value == "" {
			return fmt.Errorf("%s is required with --fetch-step-config", name)
		}
		required[name] = value
	}

	endpoint, err := nhxclient.ResolveServiceEndpointFromEnv("jobs")
	if err != nil {
		return fmt.Errorf("jobs endpoint is not configured (NHX_JOBS_URL or NHX_BASE_URL): %w", err)
	}
	client := launcherSession(ctx).JobStepClient(endpoint, nhxclient.PrincipalFromEnv())

	workspace, job, step := required["NEMO_JOB_WORKSPACE"], required["NEMO_JOB_ID"], required["NEMO_JOB_STEP"]
	logger.Printf("Fetching step config for %s/%s/%s...\n", workspace, job, step)
	config, err := client.GetJobStepConfig(ctx, workspace, job, step)
	if err != nil {
		return fmt.Errorf("failed to fetch step config for %s/%s/%s: %w", workspace, job, step, err)
	}

	path := required["NEMO_JOB_STEP_CONFIG_FILE_PATH"]
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return fmt.Errorf("failed to create step config directory: %w", err)
	}
	if err := writeFileReplacing(path, config, 0o600); err != nil {
		return fmt.Errorf("failed to write step config: %w", err)
	}
	logger.Printf("Wrote step config to %s\n", path)
	return nil
}

// writeFileReplacing writes data to a new file with mode perm and renames it over
// path, so an existing destination never keeps its previous permissions.
func writeFileReplacing(path string, data []byte, perm os.FileMode) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	defer os.Remove(tmpName) // nolint:errcheck
	if err := tmp.Chmod(perm); err != nil {
		tmp.Close() // nolint:errcheck
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		tmp.Close() // nolint:errcheck
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmpName, path)
}

// secretReference represents a mapping from an environment variable to a secret
type secretReference struct {
	envVarName string
	workspace  string
	secretName string
	// secretID is the ID the Secret had when the Job was authorized. Empty for the platform's environment-backed
	// default NGC API key, which has no stored entity.
	secretID string
}

var (
	// environmentVariableName matches the names the Jobs service accepts for from_secret variables.
	environmentVariableName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)
	// recordedSecretID matches the IDs the entity store generates; empty is the default NGC key's binding.
	recordedSecretID = regexp.MustCompile(`^[A-Za-z0-9_.-]*$`)
	// encodedReferenceSegment matches a percent-encoded workspace or name: unreserved characters and %XX escapes.
	encodedReferenceSegment = regexp.MustCompile(`^(?:[A-Za-z0-9_.~-]|%[0-9A-Fa-f]{2})+$`)
)

// parseSecretReferences parses NEMO_JOB_SECRETS: comma-separated ENV=workspace/name#id entries, workspace and name
// percent-encoded. The ID is empty for the default NGC API key; an entry without '#' predates IDs and is refused.
// The Python subprocess runtime shares this grammar through cmd/testdata/secret_references.json.
func parseSecretReferences(secretsEnv string) ([]secretReference, error) {
	if secretsEnv == "" {
		return nil, nil
	}

	pairs := strings.Split(secretsEnv, ",")
	result := make([]secretReference, 0, len(pairs))

	for _, pair := range pairs {
		pair = strings.Trim(pair, " \t")
		if pair == "" {
			continue
		}

		if strings.Count(pair, "=") != 1 {
			return nil, fmt.Errorf("invalid secret reference format: %s (expected ENV_VAR=workspace/secret_name#secret_id)", pair)
		}
		envVarName, reference, _ := strings.Cut(pair, "=")
		if !environmentVariableName.MatchString(envVarName) {
			return nil, fmt.Errorf("invalid environment variable name in secret reference: %q", envVarName)
		}

		hash := strings.LastIndex(reference, "#")
		if hash < 0 {
			return nil, fmt.Errorf("secret %s for %s: no Secret ID was recorded when the job was authorized, so the "+
				"launcher cannot confirm it is the Secret the job was given. Resubmit the job", reference, envVarName)
		}
		secretRef, secretID := reference[:hash], reference[hash+1:]
		if !recordedSecretID.MatchString(secretID) {
			return nil, fmt.Errorf("invalid secret ID in secret reference for %s: %q", envVarName, secretID)
		}

		encodedWorkspace, encodedName, ok := strings.Cut(secretRef, "/")
		workspace, workspaceOK := decodeReferenceSegment(encodedWorkspace)
		secretName, nameOK := decodeReferenceSegment(encodedName)
		if !ok || !workspaceOK || !nameOK {
			return nil, fmt.Errorf("invalid secret reference format: %q (expected workspace/secret_name)", secretRef)
		}

		result = append(result, secretReference{
			envVarName: envVarName,
			workspace:  workspace,
			secretName: secretName,
			secretID:   secretID,
		})
	}

	return result, nil
}

// decodeReferenceSegment decodes a percent-encoded workspace or name. It reports false for anything but unreserved
// characters and %XX escapes, for invalid UTF-8, and for a decoded '/', the same rules the Python subprocess runtime
// applies. Other decoded characters are allowed: the fetch escapes them again.
func decodeReferenceSegment(segment string) (string, bool) {
	if !encodedReferenceSegment.MatchString(segment) {
		return "", false
	}
	decoded, err := url.PathUnescape(segment)
	if err != nil || !utf8.ValidString(decoded) {
		return "", false
	}
	if strings.Contains(decoded, "/") {
		return "", false
	}
	return decoded, true
}

func fetchSecretsWithContext(ctx context.Context, client nhxclient.SecretClient, secretRefs []secretReference) ([]string, error) {
	if len(secretRefs) == 0 {
		return nil, nil
	}

	envVars := make([]string, 0, len(secretRefs))

	for _, ref := range secretRefs {
		logger.Printf("Fetching secret %s from workspace %s...\n", ref.secretName, ref.workspace)
		requestCtx, cancel := context.WithTimeout(ctx, secretFetchTimeout)
		secret, err := client.GetSecret(requestCtx, ref.workspace, ref.secretName)
		cancel()
		if err != nil {
			return nil, fmt.Errorf("failed to fetch secret %s/%s: %w", ref.workspace, ref.secretName, err)
		}

		// Rotating a Secret's value keeps its ID; deleting it and creating another under the name does not.
		// The empty binding is the env-backed default NGC key's, and only its explicit null ID matches it.
		if (ref.secretID == "" && secret.ID != nil) || (ref.secretID != "" && (secret.ID == nil || *secret.ID != ref.secretID)) {
			return nil, fmt.Errorf("secret %s/%s was replaced after the job was submitted: it no longer has the ID "+
				"the job was authorized with. Resubmit the job to use the new Secret", ref.workspace, ref.secretName)
		}

		// Use the specified environment variable name
		envVar := fmt.Sprintf("%s=%s", ref.envVarName, secret.Value)
		envVars = append(envVars, envVar)
		logger.Printf("Successfully fetched secret %s and mapped to %s\n", ref.secretName, ref.envVarName)
	}

	return envVars, nil
}

func workloadEnvFromParent() []string {
	env := os.Environ()
	filtered := make([]string, 0, len(env))
	for _, item := range env {
		key, _, _ := strings.Cut(item, "=")
		if key == jobLogSourceEnv || strings.HasPrefix(key, "NHX_JOB_LAUNCHER_") {
			continue
		}
		filtered = append(filtered, item)
	}
	return filtered
}

// applyApplicationLogDefaults leaves workload-owned exporter settings intact,
// including credentials supplied by the image or fetched as Secrets.
func applyApplicationLogDefaults(env []string) []string {
	configuration := os.Getenv(applicationLogEnv)
	if configuration == "" {
		return env
	}
	for _, item := range env {
		key, _, _ := strings.Cut(item, "=")
		switch key {
		case "OTEL_LOGS_EXPORTER",
			"OTEL_PYTHON_EXPORTER_OTLP_GRPC_CREDENTIAL_PROVIDER",
			"OTEL_PYTHON_EXPORTER_OTLP_GRPC_LOGS_CREDENTIAL_PROVIDER",
			"OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER",
			"OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER":
			return env
		}
		if strings.HasPrefix(key, "OTEL_EXPORTER_OTLP_") &&
			!strings.HasPrefix(key, "OTEL_EXPORTER_OTLP_METRICS_") &&
			!strings.HasPrefix(key, "OTEL_EXPORTER_OTLP_TRACES_") {
			return env
		}
	}

	var defaults map[string]string
	if err := json.Unmarshal([]byte(configuration), &defaults); err != nil || defaults["OTEL_LOGS_EXPORTER"] != "otlp" {
		logger.Print("Could not read task application log defaults")
		return env
	}
	for _, key := range []string{
		"OTEL_LOGS_EXPORTER", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
		"OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", "OTEL_EXPORTER_OTLP_LOGS_INSECURE",
	} {
		if value, ok := defaults[key]; ok {
			env = append(env, key+"="+value)
		}
	}
	return env
}

// runExecWithStdin sets up OTEL and runs the specified command with stdin
func runExecWithStdin(args []string) (exitCode int, err error) {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	ctx = withLauncherSession(ctx)
	defer stop()

	otelShutdown, _, err := setupOTELSDK(ctx)
	if err != nil {
		return 1, err
	}
	// Handle shutdown properly so nothing leaks.
	defer func() {
		err = errors.Join(err, otelShutdown(context.Background()))
	}()

	return runExec(ctx, args, os.Stdin)
}

// runExec runs the specified command with arguments, injecting secrets as environment variables if specified
func runExec(ctx context.Context, args []string, stdinReader io.Reader) (int, error) {
	taskIO, closeTaskIO := setupTaskIOTracker(ctx)
	defer closeTaskIO()
	return runTask(ctx, args, stdinReader, taskIO)
}

func runTask(ctx context.Context, args []string, stdinReader io.Reader, taskIO *taskIOTracker) (int, error) {
	ctx = withLauncherSession(ctx)
	// Command and arguments
	cmdName := args[0]
	cmdArgs := []string{}
	if len(args) > 1 {
		cmdArgs = args[1:]
	}

	// Prepare the subprocess
	cmd := exec.Command(cmdName, cmdArgs...)

	// Inherit parent environment, excluding launcher-private control variables.
	cmd.Env = workloadEnvFromParent()

	if fetchStepConfig {
		if err := writeStepConfigFromAPI(ctx); err != nil {
			logger.Printf("Error: %v\n", err)
			return 1, err
		}
	}

	// Parse and fetch secrets if NEMO_JOB_SECRETS is set
	secretsEnv := os.Getenv("NEMO_JOB_SECRETS")
	if secretsEnv != "" {
		secretRefs, err := parseSecretReferences(secretsEnv)
		if err != nil {
			logger.Printf("Error parsing NEMO_JOB_SECRETS: %v\n", err)
			return 1, err
		}

		if len(secretRefs) > 0 {
			secretEndpoint, err := nhxclient.ResolveServiceEndpointFromEnv("secrets")
			if err != nil {
				logger.Printf("Error: NHX_SECRETS_URL or NHX_BASE_URL is required when NEMO_JOB_SECRETS is set: %v\n", err)
				return 1, fmt.Errorf("secrets endpoint is not configured: %w", err)
			}

			// Build auth context from NHX_PRINCIPAL JSON env var set by the jobs controller
			principal := nhxclient.PrincipalFromEnv()

			session := launcherSession(ctx)
			secretEnvVars, err := fetchSecretsWithContext(ctx, secretClient(session, secretEndpoint, principal), secretRefs)
			if err != nil {
				logger.Printf("Error fetching secrets: %v\n", err)
				return 1, err
			}

			// Add secret environment variables to subprocess
			cmd.Env = append(cmd.Env, secretEnvVars...)
			logger.Printf("Injected %d secret(s) as environment variables\n", len(secretEnvVars))
		}
	}

	cmd.Env = applyApplicationLogDefaults(cmd.Env)

	// Set up process group so we can forward signals to the subprocess and its children
	cmd.SysProcAttr = &syscall.SysProcAttr{
		Setpgid: true,
	}

	// Connect stdin from parent process or os.Stdin to subprocess
	if stdinReader != nil {
		cmd.Stdin = stdinReader
	}

	// Get stdout pipe
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		logger.Printf("Error creating stdout pipe: %v\n", err)
		return 1, err
	}

	// Optionally capture stderr as well
	stderr, err := cmd.StderrPipe()
	if err != nil {
		logger.Printf("Error creating stderr pipe: %v\n", err)
		return 1, err
	}

	// Start the command
	if ctx.Err() != nil {
		logger.Printf("Terminated before starting main process: %v\n", ctx.Err())
		return 1, ctx.Err()
	}
	if taskIO != nil {
		taskIO.beforeStart()
	}
	if err := cmd.Start(); err != nil {
		logger.Printf("Error starting command: %v\n", err)
		return 1, err
	}
	var stopTaskIO func()
	if taskIO != nil {
		stopTaskIO = taskIO.startPolling(cmd.Process.Pid)
	}

	consoleLogger, closeConsoleLogs := setupConsoleLogs(ctx)
	defer closeConsoleLogs()

	// WaitGroup to ensure all output is processed before returning
	var wg sync.WaitGroup

	// Function to tail output
	tailOutput := func(reader io.Reader, level slog.Level, stream string) {
		defer wg.Done()
		var streamLogger *slog.Logger
		if consoleLogger != nil {
			streamLogger = consoleLogger.With("log.iostream", stream)
		}
		// Keep reading until EOF. A bufio.Scanner stops at its 64KB token limit,
		// and then the child blocks writing to a pipe nobody drains. Progress bars
		// redraw with \r and no \n, so they hit that limit.
		forEachLogLine(reader, func(line string) {
			fmt.Println(line) // Print to console without any extra formatting, so it can be captured by stdout logging collectors
			lineLevel := logLevel(line, level)
			slog.Log(context.Background(), lineLevel, line)
			if streamLogger != nil {
				streamLogger.Log(context.Background(), lineLevel, line)
			}
		})
	}

	// Stream stdout and stderr concurrently
	wg.Add(2)
	go tailOutput(stdout, slog.LevelInfo, "stdout")
	go tailOutput(stderr, slog.LevelError, "stderr")

	// Log that we are launching to application
	logger.Printf("Running main process: %s %v\n", cmdName, cmdArgs)

	// Forward signals
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, syscall.SIGINT, syscall.SIGTERM, syscall.SIGQUIT)

	go func() {
		for sig := range signals {
			logger.Printf("Received signal: %s, forwarding to subprocess...\n", sig)
			syscall.Kill(signalTarget(cmd.Process.Pid, sig.(syscall.Signal), os.Getenv("NHX_SIGTERM_MODE")), sig.(syscall.Signal)) // nolint:errcheck
		}
	}()

	// Wait for all output to be read before calling cmd.Wait().
	// cmd.Wait() closes stdout/stderr pipes, so readers must finish first.
	// Once readers finish, all log records have been submitted to the OTEL
	// batch processor. The deferred otelShutdown in runExecWithStdin flushes
	// remaining batches before the process exits.
	wg.Wait()

	// Now that all output has been read, wait for the process to finish.
	err = cmd.Wait()
	if taskIO != nil {
		stopTaskIO()
		taskIO.afterWait(cmd.ProcessState != nil)
	}

	exitCode := cmd.ProcessState.ExitCode()
	if err != nil {
		logger.Printf("Process exited with error: %v\n", err)
		return exitCode, err
	}

	logger.Printf("Process completed successfully.")
	return exitCode, nil
}

// maxLogLineBytes caps one emitted log line. A longer run of bytes with no
// line break is split so the reader never stops and the child cannot block
// on a full pipe.
const maxLogLineBytes = 64 * 1024

// forEachLogLine calls fn for each line from r until EOF or a read error.
// It never stops early, so the child process cannot block on a full pipe.
//
// A bare \r discards the text before it when another snapshot follows, as a
// progress bar redraw does. The text still pending at the next \n, or at EOF
// when nothing follows the \r, is logged. \r\n is one break.
func forEachLogLine(r io.Reader, fn func(line string)) {
	br := bufio.NewReaderSize(r, 32*1024)
	pending := make([]byte, 0, 256)
	replaced := false
	emit := func(line []byte) {
		if replaced {
			line = trimRightSpace(line)
		}
		fn(string(line))
		pending = pending[:0]
		replaced = false
	}
	for {
		b, err := br.ReadByte()
		if err != nil {
			if len(pending) > 0 {
				emit(pending)
			}
			return
		}
		switch b {
		case '\n':
			emit(pending)
		case '\r':
			next, readErr := br.ReadByte()
			if readErr == nil && next == '\n' {
				emit(pending)
				continue
			}
			if readErr != nil {
				// No later snapshot replaces this one. A program that finishes
				// on a carriage return, with no newline, would otherwise lose
				// its last line.
				if len(pending) > 0 {
					emit(pending)
				}
				return
			}
			_ = br.UnreadByte()
			// The following snapshot overwrites this one. Keep reading so the
			// pipe drains, and log whichever snapshot a newline leaves in place.
			pending = pending[:0]
			replaced = true
		default:
			pending = append(pending, b)
			if len(pending) >= maxLogLineBytes {
				cut := splitAtRuneBoundary(pending)
				fn(string(pending[:cut]))
				rest := append([]byte(nil), pending[cut:]...)
				pending = append(pending[:0], rest...)
				replaced = false
			}
		}
	}
}

// trimRightSpace drops the trailing spaces a carriage-return progress bar
// appends so the next snapshot covers the previous one.
func trimRightSpace(line []byte) []byte {
	end := len(line)
	for end > 0 && line[end-1] == ' ' {
		end--
	}
	return line[:end]
}

// splitAtRuneBoundary returns a cut index at or before len(line) that does
// not divide a UTF-8 sequence. A 64KB cap falling inside a multibyte
// character would otherwise show up as a replacement glyph in the log.
func splitAtRuneBoundary(line []byte) int {
	cut := len(line)
	for i := 0; i < utf8.UTFMax && cut > 0; i++ {
		if utf8.Valid(line[:cut]) {
			return cut
		}
		cut--
	}
	return len(line)
}

// logLevel preserves an application's explicit textual level even when the
// application writes all logs to stderr. Many Python logging configurations do
// that, so treating every stderr line as an error mislabels INFO and WARNING
// records in OpenTelemetry. Unprefixed stderr remains an error.
func logLevel(line string, fallback slog.Level) slog.Level {
	prefix := strings.TrimSpace(line)
	marker, rest := nextLogPrefix(prefix)
	if _, err := time.Parse("15:04:05", marker); err == nil {
		marker, _ = nextLogPrefix(strings.TrimSpace(rest))
	}

	switch marker {
	case "DEBUG":
		return slog.LevelDebug
	case "INFO":
		return slog.LevelInfo
	case "WARNING", "WARN":
		return slog.LevelWarn
	case "ERROR", "CRITICAL":
		return slog.LevelError
	default:
		return fallback
	}
}

func nextLogPrefix(line string) (string, string) {
	if !strings.HasPrefix(line, "[") {
		return "", line
	}
	end := strings.IndexByte(line, ']')
	if end < 0 {
		return "", line
	}
	return line[1:end], line[end+1:]
}
