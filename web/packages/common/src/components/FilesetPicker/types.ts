// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FilesetFileOutput,
  FilesetOutput,
  FilesetPurpose,
} from '@nemo/sdk/generated/platform/schema';
import type { ReactNode } from 'react';

export interface FilesetPickerNoun {
  readonly one: string;
  readonly many: string;
}

export const DEFAULT_FILESET_PICKER_NOUN: FilesetPickerNoun = { one: 'fileset', many: 'filesets' };

export type FilesetPickerPurpose = FilesetPurpose | readonly FilesetPurpose[];

export type FilesetSelectionError = 'missing' | 'unavailable';

export interface FilesetFileValue {
  /** `workspace/name`, or null. */
  filesetRef: string | null;
  /** Path inside the fileset, or null. Always null while `filesetRef` is null. */
  filePath: string | null;
}

export interface FilesetFileSelection {
  fileset?: FilesetOutput;
  file?: FilesetFileOutput;
}

export interface FilePreview {
  text: string;
  /** Rows in the whole file, when the loader read them from its metadata (parquet). */
  totalRows?: number;
}

/** The start of a file to show, or null when its content is binary. */
export type LoadFilePreview = (
  workspace: string,
  filesetName: string,
  filePath: string,
  signal: AbortSignal
) => Promise<FilePreview | null>;

export interface FilesetFileSection {
  id: string;
  label: string;
  required: boolean;
  showSampleCount?: boolean;
  /** Shown when no file is assigned. Required sections default to "No {label} found". */
  emptyMessage?: ReactNode;
}

/** Files for each section by id, in the order to show them. Unassigned files are left out. */
export type AssignFilesetFiles = (
  files: readonly FilesetFileOutput[]
) => Partial<Record<string, readonly FilesetFileOutput[]>>;
