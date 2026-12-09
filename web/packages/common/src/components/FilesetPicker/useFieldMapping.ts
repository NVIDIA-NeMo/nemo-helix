// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  autoSelectMapping,
  detectColumns,
  type FieldMapping,
  type SampleRow,
} from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import { useUploadRevision } from '@nemo/common/src/components/FilesetPicker/useUploadRevision';
import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

/** What belongs to one selection `key`: the explicit choices and the loaded rows. */
interface SelectionState {
  key: string | null;
  choices: FieldMapping;
  rows: readonly SampleRow[] | undefined;
}

export interface UseFieldMappingOptions {
  /** Required columns the form declares, e.g. ['input', 'reference']. */
  requiredColumns: readonly string[];
  fileset?: FilesetOutput;
  /** Chosen file. */
  file?: FilesetFileOutput;
  /** While true, nothing resets. The end of an upload counts as the file's content possibly changing. */
  uploading?: boolean;
  /** Reads the chosen file's sample rows. Called with the chosen file's path and an AbortSignal. */
  readSampleRows: (path: string, signal: AbortSignal) => Promise<readonly SampleRow[]>;
}

export interface UseFieldMappingResult {
  /** A file is chosen and the form declares required columns. */
  active: boolean;
  /** undefined until the current file's rows have loaded (and whenever inactive). Stable identity per read. */
  rows: readonly SampleRow[] | undefined;
  /** detectColumns(rows); [] while rows are undefined. */
  columns: string[];
  isLoadingRows: boolean;
  /** Effective required->source pairs: auto-selected merged with explicit choices (explicit wins). */
  mapping: FieldMapping;
  setColumn: (requiredColumn: string, sourceColumn: string) => void;
}

/**
 * Reads the chosen file's sample rows and tracks which source column feeds each required column.
 *
 * The rows and the explicit choices belong to one selection: the upload revision, fileset, file
 * path and size, and required columns. Changing any of them, including deselecting the file, drops
 * the rows, columns and choices in the same render, so nothing from the old selection is ever
 * shown. Re-selecting a file starts fresh. A new `file` object, `requiredColumns` array or
 * `readSampleRows` function with the same contents changes nothing. While `uploading`, the upload
 * itself resets nothing, but a changed file path or size, fileset or required columns still does;
 * the end of an upload resets too, because the file's content may have changed.
 */
export const useFieldMapping = ({
  requiredColumns,
  fileset,
  file,
  uploading = false,
  readSampleRows,
}: UseFieldMappingOptions): UseFieldMappingResult => {
  const latest = useRef({ file, readSampleRows });
  useEffect(() => {
    latest.current = { file, readSampleRows };
  });

  const uploadRevision = useUploadRevision(uploading);
  const active = !!file && requiredColumns.length > 0;
  const key = active
    ? JSON.stringify([
        uploadRevision,
        fileset?.workspace,
        fileset?.name,
        file.path,
        file.size,
        requiredColumns,
      ])
    : null;

  // Reset while rendering, like the upload revision, so the first render after a selection change
  // already has no rows or choices. Ignoring state from another key would let a deselected file's
  // old choices come back when it is chosen again.
  const [state, setState] = useState<SelectionState>({ key, choices: {}, rows: undefined });
  if (state.key !== key) {
    setState({ key, choices: {}, rows: undefined });
  }

  useEffect(() => {
    const { file: readFile, readSampleRows: read } = latest.current;
    if (key === null || !readFile) {
      return;
    }
    const controller = new AbortController();
    // A failed read counts as an empty file, which the form reports as missing columns.
    read(readFile.path, controller.signal).then(
      (rows) => finish(rows),
      () => finish([])
    );
    function finish(rows: readonly SampleRow[]) {
      if (!controller.signal.aborted) {
        setState((current) => (current.key === key ? { ...current, rows } : current));
      }
    }
    return () => controller.abort();
  }, [key]);

  const { rows, choices } = state;
  const columns = useMemo(() => (rows ? detectColumns(rows) : []), [rows]);
  const mapping = useMemo(
    () => ({ ...autoSelectMapping(requiredColumns, columns), ...choices }),
    [requiredColumns, columns, choices]
  );
  const setColumn = useCallback((requiredColumn: string, sourceColumn: string) => {
    setState((current) => ({
      ...current,
      choices: { ...current.choices, [requiredColumn]: sourceColumn },
    }));
  }, []);

  return { active, rows, columns, isLoadingRows: active && rows === undefined, mapping, setColumn };
};
