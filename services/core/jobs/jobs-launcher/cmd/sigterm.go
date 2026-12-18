// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import "syscall"

// signalTarget is where to send sig. SIGTERM goes to the wrapper alone when the platform sets sigtermModePause
// (a scheduler can preempt the pod): the wrapper holds it for a pause, or passes it to the group on a cancel.
func signalTarget(pid int, sig syscall.Signal, sigtermMode string) int {
	if sig == syscall.SIGTERM && sigtermMode == "pause" {
		return pid
	}
	return -pid
}
