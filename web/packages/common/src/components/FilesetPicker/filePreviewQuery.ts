// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getFilesetFileContentQueryKey } from '@nemo/common/src/api/filesets/filesetPages';
import type { LoadFilePreview } from '@nemo/common/src/components/FilesetPicker/types';
import { isBinaryExtension } from '@nemo/common/src/utils/binaryFile';
import { queryOptions } from '@tanstack/react-query';

export const filePreviewQueryOptions = (
  workspace: string,
  filesetName: string,
  filePath: string,
  loadContent: LoadFilePreview
) =>
  queryOptions({
    queryKey: [...getFilesetFileContentQueryKey(workspace, filesetName, filePath), 'preview'],
    queryFn: ({ signal }) => loadContent(workspace, filesetName, filePath, signal),
    enabled: !isBinaryExtension(filePath),
    staleTime: Infinity,
  });
