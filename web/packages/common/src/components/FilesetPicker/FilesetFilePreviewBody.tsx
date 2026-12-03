// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FileContentPreview } from '@nemo/common/src/components/FileContentPreview';
import { filePreviewQueryOptions } from '@nemo/common/src/components/FilesetPicker/filePreviewQuery';
import type { LoadFilePreview } from '@nemo/common/src/components/FilesetPicker/types';
import { isBinaryExtension } from '@nemo/common/src/utils/binaryFile';
import { Flex, Text } from '@nvidia/foundations-react-core';
import { useQuery } from '@tanstack/react-query';
import type { FC } from 'react';

interface FilesetFilePreviewBodyProps {
  workspace: string;
  filesetName: string;
  filePath: string;
  loadContent: LoadFilePreview;
}

export const FilesetFilePreviewBody: FC<FilesetFilePreviewBodyProps> = ({
  workspace,
  filesetName,
  filePath,
  loadContent,
}) => {
  const binary = isBinaryExtension(filePath);
  const preview = useQuery(filePreviewQueryOptions(workspace, filesetName, filePath, loadContent));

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
      // Parquet previews are JSONL; the path only picks the highlighting.
      file={{ path: filePath.replace(/\.parquet$/i, '.jsonl') }}
      content={preview.data?.text}
      isLoading={preview.isPending}
      error={preview.error}
    />
  );
};
