// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createId } from '@nemo/common/src/utils/createId';

export interface KeyValueRow {
  readonly id: string;
  readonly key: string;
  readonly value: string;
}

export const createKeyValueRow = (key = '', value = ''): KeyValueRow => ({
  id: createId('key-value-row'),
  key,
  value,
});

export const withMinimumOneRow = (rows: KeyValueRow[]): KeyValueRow[] =>
  rows.length > 0 ? rows : [createKeyValueRow()];
