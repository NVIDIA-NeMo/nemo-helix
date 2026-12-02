// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FieldMapping,
  SampleRow,
} from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import type { FC, ReactNode } from 'react';

export interface FilesetFieldMappingProps {
  /** A file is chosen and the form declares required columns (from useFieldMapping). Inactive renders nothing. */
  active: boolean;
  /** Section title, supplied by the form, e.g. 'Field mapping'. */
  title: ReactNode;
  /** Form-supplied help text under the title. */
  helpText: ReactNode;
  requiredColumns: readonly string[];
  /** Columns detected in the file. */
  columns: readonly string[];
  /** Sample rows (undefined while loading). */
  rows: readonly SampleRow[] | undefined;
  isLoadingRows?: boolean;
  /** Effective required->source pairs. */
  mapping: FieldMapping;
  onChange: (requiredColumn: string, sourceColumn: string) => void;
}

export const FilesetFieldMapping: FC<FilesetFieldMappingProps> = () => null;
