// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type DownloadFilesetFile,
  getFilesetFileQueryKey,
} from '@nemo/common/src/api/filesets/filesetPages';
import { FileContentPreview } from '@nemo/common/src/components/FileContentPreview';
import { readFilePreview } from '@nemo/common/src/components/FilesetPicker/readFilePreview';
import { isBinaryExtension } from '@nemo/common/src/utils/binaryFile';
import { Flex, Text } from '@nvidia/foundations-react-core';
import { useQuery } from '@tanstack/react-query';
import type { FC } from 'react';

interface FilesetFilePreviewBodyProps {
  workspace: string;
  filesetName: string;
  filePath: string;
  downloadFile: DownloadFilesetFile;
}

export const FilesetFilePreviewBody: FC<FilesetFilePreviewBodyProps> = ({
  workspace,
  filesetName,
  filePath,
  downloadFile,
}) => {
  const binary = isBinaryExtension(filePath);
  const preview = useQuery({
    queryKey: [...getFilesetFileQueryKey(workspace, filesetName, filePath), 'preview'],
    queryFn: async ({ signal }) =>
      readFilePreview(await downloadFile(workspace, filesetName, filePath, signal), filePath),
    enabled: !binary,
    staleTime: Infinity,
  });

  if (binary || preview.data === null) {
    return (
      <Flex align="center" justify="center" className="h-full">
        <Text kind="body/regular/md" className="text-secondary">
          Preview isn't available for binary files.
        </Text>
      </Flex>
    );
  }

  return (
    <FileContentPreview
      file={{ path: filePath }}
      content={preview.data}
      isLoading={preview.isPending}
      error={preview.error}
    />
  );
};
