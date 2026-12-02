// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FieldMapping,
  SampleRow,
} from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';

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

export const useFieldMapping = (options: UseFieldMappingOptions): UseFieldMappingResult => {
  void options;
  throw new Error('not implemented');
};
