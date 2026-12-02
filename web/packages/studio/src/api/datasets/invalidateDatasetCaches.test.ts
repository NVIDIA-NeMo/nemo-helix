// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getFilesetFileContentQueryKey } from '@nemo/common/src/api/filesets/filesetPages';
import { invalidateDatasetCaches } from '@studio/api/datasets/invalidateDatasetCaches';
import { queryClient } from '@studio/api/queryClient';

describe('invalidateDatasetCaches', () => {
  afterEach(() => {
    queryClient.clear();
  });

  it('refreshes the fileset file preview along with the file content', async () => {
    const previewKey = [...getFilesetFileContentQueryKey('ws', 'data', 'train.jsonl'), 'preview'];
    queryClient.setQueryData(previewKey, 'old rows');

    await invalidateDatasetCaches('ws', 'data', ['content'], 'train.jsonl');

    expect(queryClient.getQueryState(previewKey)?.isInvalidated).toBe(true);
  });
});
