// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"syscall"
	"testing"
)

func TestSignalTarget(t *testing.T) {
	cases := []struct {
		sig  syscall.Signal
		mode string
		want int
	}{
		{syscall.SIGTERM, "", -100},
		{syscall.SIGTERM, "pause", 100},
		{syscall.SIGINT, "pause", -100},
	}
	for _, c := range cases {
		if got := signalTarget(100, c.sig, c.mode); got != c.want {
			t.Errorf("signalTarget(%v, %q) = %d, want %d", c.sig, c.mode, got, c.want)
		}
	}
}
