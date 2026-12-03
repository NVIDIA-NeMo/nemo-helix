// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"log"
	"os"

	"github.com/NVIDIA-NeMo/nemo-helix/services/core/jobs/jobs-launcher/nhxclient"
	"github.com/spf13/cobra"
)

var logger = log.New(os.Stdout, "[launcher] ", log.LstdFlags)

var rootCmd = &cobra.Command{
	Use:   "jobs-launcher",
	Short: "Jobs Launcher supervises subprocesses and handles setup tasks",
}

// Execute runs the root command
func Execute() {
	if err := nhxclient.TrustPlatformCAFromEnv(); err != nil {
		logger.Printf("Platform CA configuration failed: %v", err)
		os.Exit(1)
	}
	if err := rootCmd.Execute(); err != nil {
		logger.Printf("Command execution failed: %v", err)
		os.Exit(1)
	}
	// os.Exit here instead of in the cobra Run callback so that deferred
	// functions (OTEL shutdown / log flush) in runExecWithStdin run first.
	if launcherExitCode != 0 {
		os.Exit(launcherExitCode)
	}
}
