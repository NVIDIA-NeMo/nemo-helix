// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';

/** What the Studio service reports at `<base>/version.json` for the build it is serving. */
export interface StudioVersion {
  /** Hash of the build's index.html; changes whenever any bundled file does. */
  readonly build: string;
  /** The platform's code revision, for diagnostics; empty when unknown. */
  readonly revision: string;
}

/** How often a visible tab asks which build is being served. */
export const VERSION_POLL_INTERVAL_MS = 2 * 60_000;
/** Longest wait between checks while they keep failing (for example, mid-upgrade). */
export const VERSION_POLL_MAX_BACKOFF_MS = 5 * 60_000;
/** A tab regaining focus checks at once, unless it checked more recently than this. */
export const VERSION_FOCUS_CHECK_MIN_MS = 30_000;
const VERSION_FETCH_TIMEOUT_MS = 10_000;

const isStudioVersion = (value: unknown): value is StudioVersion =>
  typeof value === 'object' &&
  value !== null &&
  'build' in value &&
  typeof value.build === 'string' &&
  value.build !== '' &&
  'revision' in value &&
  typeof value.revision === 'string';

/** Asks the Studio service which build it is serving. Rejects on any failure. */
export const fetchStudioVersion = async (url: string): Promise<StudioVersion> => {
  const response = await fetch(url, {
    cache: 'no-store',
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
    signal: AbortSignal.timeout(VERSION_FETCH_TIMEOUT_MS),
  });
  if (!response.ok) {
    throw new Error(`Studio version check failed with HTTP ${response.status}`);
  }
  const body: unknown = await response.json();
  if (!isStudioVersion(body)) {
    throw new Error('Studio version check returned an unexpected body');
  }
  return body;
};

export interface VersionPollerOptions {
  /** The build this tab loaded. */
  readonly currentBuild: string;
  readonly fetchVersion: () => Promise<StudioVersion>;
  /** Called once, when the server serves a different build. Polling has stopped by then. */
  readonly onNewVersion: (version: StudioVersion) => void;
  readonly intervalMs?: number;
  readonly maxBackoffMs?: number;
  readonly focusCheckMinMs?: number;
  /** Injected for tests. */
  readonly isHidden?: () => boolean;
  readonly now?: () => number;
  readonly random?: () => number;
}

export interface VersionPoller {
  start: () => void;
  stop: () => void;
}

/**
 * Checks every `intervalMs` (±10%) whether the server serves a different build than this tab
 * loaded. Failed checks back off exponentially up to `maxBackoffMs` and reset on success. A hidden
 * tab does not poll: it checks when it becomes visible or regains focus, at most once per
 * `focusCheckMinMs`.
 */
export const createVersionPoller = ({
  currentBuild,
  fetchVersion,
  onNewVersion,
  intervalMs = VERSION_POLL_INTERVAL_MS,
  maxBackoffMs = VERSION_POLL_MAX_BACKOFF_MS,
  focusCheckMinMs = VERSION_FOCUS_CHECK_MIN_MS,
  isHidden = () => document.hidden,
  now = () => Date.now(),
  random = () => Math.random(),
}: VersionPollerOptions): VersionPoller => {
  let active = false;
  let checking = false;
  let failures = 0;
  let lastCheckAt = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;

  function clearTimer() {
    if (timer !== undefined) {
      clearTimeout(timer);
    }
    timer = undefined;
  }

  function nextDelay(): number {
    const base = failures === 0 ? intervalMs : Math.min(intervalMs * 2 ** failures, maxBackoffMs);
    // Spread out tabs opened together so they don't all ask at the same moment after an upgrade.
    return Math.round(base * (0.9 + 0.2 * random()));
  }

  function schedule(delayMs: number) {
    clearTimer();
    if (active) {
      timer = setTimeout(onTimer, delayMs);
    }
  }

  async function check() {
    if (!active || checking) {
      return;
    }
    checking = true;
    clearTimer();
    lastCheckAt = now();
    try {
      const version = await fetchVersion();
      failures = 0;
      if (active && version.build !== currentBuild) {
        stop();
        onNewVersion(version);
        return;
      }
    } catch (error) {
      failures += 1;
      logger.debug('Studio version check failed', error);
    } finally {
      checking = false;
    }
    // A hidden tab waits for visibilitychange or focus instead of polling in the background.
    if (!isHidden()) {
      schedule(nextDelay());
    }
  }

  function onTimer() {
    timer = undefined;
    if (!isHidden()) {
      void check();
    }
  }

  function onVisible() {
    if (!active || checking || isHidden()) {
      return;
    }
    const elapsed = now() - lastCheckAt;
    if (elapsed >= focusCheckMinMs) {
      void check();
    } else if (timer === undefined) {
      schedule(Math.max(nextDelay() - elapsed, 0));
    }
  }

  function stop() {
    active = false;
    clearTimer();
    document.removeEventListener('visibilitychange', onVisible);
    window.removeEventListener('focus', onVisible);
  }

  function start() {
    if (active) {
      return;
    }
    active = true;
    lastCheckAt = now();
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onVisible);
    schedule(nextDelay());
  }

  return { start, stop };
};
