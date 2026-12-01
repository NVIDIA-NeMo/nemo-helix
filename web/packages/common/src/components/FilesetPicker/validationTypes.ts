// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';

/**
 * - `fileset`: depends only on the fileset and its file listing (names, sizes).
 * - `file`: depends on the chosen file, so it waits until a file is chosen.
 */
export type FilesetCheckScope = 'fileset' | 'file';

/** Passed, failed (required check not met), optional not met (informational), or not checked yet. */
export type FilesetCheckState = 'passed' | 'failed' | 'optional-not-met' | 'not-checked';

export interface FilesetValidationContext {
  fileset: FilesetOutput;
  /** The fileset's file listing. */
  files: readonly FilesetFileOutput[];
  /** The chosen file. Always set for `scope: 'file'` checks. */
  file?: FilesetFileOutput;
  /** Reads the start of a file's content. Memoised per run, so checks can share a read. */
  readSample: (path: string) => Promise<string>;
  /** Aborted when the selection changes. Pass it on to any request the check makes. */
  signal: AbortSignal;
}

export interface FilesetValidationCheck {
  id: string;
  /** What is required. Shown on passed and not-checked rows. */
  rule: string;
  /** One-line instruction for fixing the problem. Shown on failed rows. */
  remedy: string;
  /** Defaults to `fileset`. */
  scope?: FilesetCheckScope;
  /** An unmet optional check is informational. It counts as passed and never blocks validity. */
  optional?: boolean;
  /**
   * Ids of checks that must pass first. An unmet optional check counts as passed, so it does not
   * hold this check back. If any other result is not a pass, this check is not run and stays
   * "not checked yet", because the earlier check already reports the cause.
   */
  dependsOn?: readonly string[];
  /** Resolves true when the requirement is met. A throw counts as not met. */
  run: (context: FilesetValidationContext) => boolean | Promise<boolean>;
}

export interface FilesetCheckResult {
  check: FilesetValidationCheck;
  state: FilesetCheckState;
}

/**
 * - `idle`: nothing to run yet (no fileset, or its listing hasn't loaded).
 * - `checking`: checks are running, or the results belong to an earlier selection.
 * - `settled`: results are for the current selection.
 */
export type FilesetValidationStatus = 'idle' | 'checking' | 'settled';
