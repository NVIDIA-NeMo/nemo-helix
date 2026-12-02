// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { SampleRow } from '@nemo/common/src/components/FilesetPicker/fieldMapping';

export const SAMPLE_ROW_LIMIT = 10;

export const parseSampleRows = (path: string, content: Blob): Promise<SampleRow[]> => {
  throw new Error('not implemented');
};
