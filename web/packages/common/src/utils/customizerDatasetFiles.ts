// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';

type DatasetSplit = 'training' | 'validation';

interface DatasetDiscoveryRule {
  dirs: readonly string[];
  filePatterns: readonly RegExp[];
}

/**
 * The rule every Customizer backend shares
 * (packages/nhx_customization_common/src/nhx/customization_common/dataset_files.py),
 * matched case-sensitively. With no file matching either split, every root .jsonl file is
 * training data.
 */
export const CUSTOMIZATION_DATASET_DISCOVERY: Record<DatasetSplit, DatasetDiscoveryRule> = {
  training: {
    dirs: ['train', 'training'],
    filePatterns: [/^train.*\.jsonl?$/, /^training.*\.jsonl?$/],
  },
  validation: {
    dirs: ['val', 'validation', 'dev'],
    filePatterns: [/^val.*\.jsonl?$/, /^validation.*\.jsonl?$/, /^dev.*\.jsonl?$/],
  },
};

const DATASET_EXTENSIONS = ['.jsonl', '.json'] as const;

const segmentsOf = (path: string): string[] => path.split('/').filter(Boolean);

const isDatasetFile = (path: string): boolean => {
  const name = path.toLowerCase();
  return DATASET_EXTENSIONS.some((ext) => name.endsWith(ext));
};

const splitOf = (segments: string[]): DatasetSplit | null => {
  for (const split of ['training', 'validation'] as const) {
    const rule = CUSTOMIZATION_DATASET_DISCOVERY[split];
    if (segments.length === 1 && rule.filePatterns.some((re) => re.test(segments[0]))) {
      return split;
    }
    if (segments.length === 2 && rule.dirs.includes(segments[0])) {
      return split;
    }
  }
  return null;
};

/** Drop `.json` files when `.jsonl` files are present, as Customizer does. */
const preferJsonl = (files: FilesetFileOutput[]): FilesetFileOutput[] => {
  const jsonl = files.filter((f) => f.path.toLowerCase().endsWith('.jsonl'));
  if (jsonl.length > 0) {
    return jsonl;
  }
  return files;
};

const byCodePoint = (a: FilesetFileOutput, b: FilesetFileOutput): number => {
  if (a.path < b.path) {
    return -1;
  }
  if (a.path > b.path) {
    return 1;
  }
  return 0;
};

/** Splits a fileset's files into the training and validation files Customizer reads. */
export const partitionDatasetFiles = (
  files: readonly FilesetFileOutput[]
): Record<DatasetSplit, FilesetFileOutput[]> => {
  // Sorted by code point, as Customizer sorts them, so both list the files in one order.
  const dataFiles = files.filter((f) => isDatasetFile(f.path)).sort(byCodePoint);
  let training = dataFiles.filter((f) => splitOf(segmentsOf(f.path)) === 'training');
  const validation = dataFiles.filter((f) => splitOf(segmentsOf(f.path)) === 'validation');
  if (training.length === 0 && validation.length === 0) {
    training = dataFiles.filter(
      (f) => segmentsOf(f.path).length === 1 && f.path.endsWith('.jsonl')
    );
  }
  return { training: preferJsonl(training), validation: preferJsonl(validation) };
};
