// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export const STALE_BUILD_RELOAD_KEY = 'stale-build-reload-at';
export const STALE_BUILD_RELOAD_COOLDOWN_MS = 10_000;

function lastReloadAt(): number {
  try {
    return Number(window.sessionStorage.getItem(STALE_BUILD_RELOAD_KEY)) || 0;
  } catch {
    return Date.now();
  }
}

function recordReload(at: number): boolean {
  try {
    window.sessionStorage.setItem(STALE_BUILD_RELOAD_KEY, String(at));
    return true;
  } catch {
    return false;
  }
}

export function reloadOnStaleChunk(event: Event): void {
  const now = Date.now();
  if (now - lastReloadAt() < STALE_BUILD_RELOAD_COOLDOWN_MS) return;
  if (!recordReload(now)) return;
  event.preventDefault();
  window.location.reload();
}
