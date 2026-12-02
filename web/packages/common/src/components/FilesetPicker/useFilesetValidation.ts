// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  SampleRow,
  FieldMapping,
} from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import { runFilesetChecks } from '@nemo/common/src/components/FilesetPicker/runFilesetChecks';
import type {
  FilesetCheckResult,
  FilesetValidationCheck,
  FilesetValidationStatus,
} from '@nemo/common/src/components/FilesetPicker/validationTypes';
import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { useEffect, useRef, useState } from 'react';

export interface UseFilesetValidationOptions {
  /**
   * Checks to run. A new array each render still re-renders the hook, but it does not restart the
   * checks: a run restarts only when a check's id or scope changes.
   */
  checks: readonly FilesetValidationCheck[];
  fileset?: FilesetOutput;
  /** The fileset's file listing. Leave undefined while it hasn't loaded, so nothing runs. */
  files?: readonly FilesetFileOutput[];
  file?: FilesetFileOutput;
  /** While true, existing results stay and no rerun starts. One recheck follows when it ends. */
  uploading?: boolean;
  /**
   * The chosen file's sample rows, with a stable identity per read. Leave undefined while they
   * haven't loaded: with a file chosen and a column check present, nothing runs until they do. A new
   * array restarts the run.
   */
  rows?: readonly SampleRow[];
  /**
   * The effective required-to-source column pairs, auto-selected ones included. A fresh object with
   * the same pairs does not restart the run; different pairs do.
   */
  mapping?: FieldMapping;
  readSample?: (path: string, signal: AbortSignal) => Promise<string>;
}

export interface UseFilesetValidationResult {
  status: FilesetValidationStatus;
  /** One entry per check, in order. All `not-checked` until a run has settled. */
  results: readonly FilesetCheckResult[];
  /** True only when every required check has finished and passed for the current selection. */
  isValid: boolean;
}

interface Outcome {
  key: string;
  results: readonly FilesetCheckResult[];
}

const notChecked = (checks: readonly FilesetValidationCheck[]): FilesetCheckResult[] =>
  checks.map((check) => ({ check, state: 'not-checked' }));

export const useFilesetValidation = ({
  checks,
  fileset,
  files,
  file,
  uploading = false,
  rows,
  mapping,
  readSample,
}: UseFilesetValidationOptions): UseFilesetValidationResult => {
  // The run effect reads these through a ref so it restarts only when the selection changes.
  const latest = useRef({ checks, fileset, files, file, rows, mapping, readSample });
  useEffect(() => {
    latest.current = { checks, fileset, files, file, rows, mapping, readSample };
  });

  // An upload can change content without changing path or size, so the end of every upload counts
  // as a change. Bumped while rendering so it lands with the new listing and the recheck runs once.
  const [uploadRevision, setUploadRevision] = useState(0);
  const [wasUploading, setWasUploading] = useState(uploading);
  if (wasUploading !== uploading) {
    setWasUploading(uploading);
    if (!uploading) {
      setUploadRevision((revision) => revision + 1);
    }
  }

  // A new rows array is new content, so it counts as a change. Bumped while rendering, like the
  // upload revision, so a pass for earlier rows is never reported as current for the new ones.
  const [rowsRevision, setRowsRevision] = useState(0);
  const [seenRows, setSeenRows] = useState(rows);
  if (seenRows !== rows) {
    setSeenRows(rows);
    setRowsRevision((revision) => revision + 1);
  }

  // Identifies what a run would check. Anything that changes the outcome has to change this key.
  // It is null (idle) without a listing, and while a chosen file's rows are needed by a column check
  // but haven't loaded.
  const waitingForRows = !!file && rows === undefined && checks.some((check) => check.column);
  const liveKey =
    fileset && files && !waitingForRows
      ? JSON.stringify([
          uploadRevision,
          rowsRevision,
          Object.entries(mapping ?? {}).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)),
          fileset.workspace,
          fileset.name,
          file?.path ?? null,
          file?.size ?? null,
          files.map((entry) => [entry.path, entry.size]),
          checks.map((check) => [check.id, check.scope ?? 'fileset']),
        ])
      : null;

  // Follows `liveKey` except during an upload, which would otherwise rerun the checks per file.
  const [runKey, setRunKey] = useState(liveKey);
  useEffect(() => {
    if (!uploading) {
      setRunKey(liveKey);
    }
  }, [uploading, liveKey]);

  const [outcome, setOutcome] = useState<Outcome | null>(null);
  useEffect(() => {
    const {
      checks: runChecks,
      fileset: runFileset,
      files: runFiles,
      file: runFile,
      rows: runRows,
    } = latest.current;
    if (runKey === null || !runFileset || !runFiles) {
      setOutcome(null);
      return;
    }
    const controller = new AbortController();
    const samples = new Map<string, Promise<string>>();
    void runFilesetChecks(runChecks, {
      fileset: runFileset,
      files: runFiles,
      file: runFile,
      rows: runRows ?? [],
      resolveColumn: (column) => latest.current.mapping?.[column],
      signal: controller.signal,
      readSample: (path) => {
        let sample = samples.get(path);
        if (!sample) {
          const read = latest.current.readSample;
          sample = read
            ? read(path, controller.signal)
            : Promise.reject(new Error('This form did not provide a way to read file content.'));
          samples.set(path, sample);
        }
        return sample;
      },
    }).then((states) => {
      // A slow earlier run must never overwrite a newer selection's results.
      if (!controller.signal.aborted) {
        setOutcome({
          key: runKey,
          results: runChecks.map((check, index) => ({ check, state: states[index] })),
        });
      }
    });
    return () => controller.abort();
  }, [runKey]);

  const isCurrent = outcome !== null && outcome.key === liveKey;
  // During an upload the earlier results stay on screen even though they no longer match.
  const showOutcome = outcome !== null && (isCurrent || uploading);

  let status: FilesetValidationStatus = 'checking';
  if (liveKey === null) {
    status = 'idle';
  } else if (showOutcome) {
    status = 'settled';
  }

  const results = showOutcome && outcome ? outcome.results : notChecked(checks);

  let isValid = false;
  if (fileset && !uploading) {
    isValid =
      checks.length === 0 ||
      (isCurrent && results.every((result) => result.check.optional || result.state === 'passed'));
  }

  return { status, results, isValid };
};
