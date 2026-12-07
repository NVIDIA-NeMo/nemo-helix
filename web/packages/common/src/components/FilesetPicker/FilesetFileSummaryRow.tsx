// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  estimateFileRows,
  type RowEstimate,
} from '@nemo/common/src/components/FilesetPicker/estimateFileRows';
import { filePreviewQueryOptions } from '@nemo/common/src/components/FilesetPicker/filePreviewQuery';
import type { LoadFilePreview } from '@nemo/common/src/components/FilesetPicker/types';
import { isBinaryExtension } from '@nemo/common/src/utils/binaryFile';
import { Eye, IconDocument } from '@nemo/icons/icons';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { Button, Text } from '@nvidia/foundations-react-core';
import { useQuery } from '@tanstack/react-query';
import type { FC } from 'react';

interface FilesetFileSummaryRowProps {
  workspace: string;
  filesetName: string;
  file: FilesetFileOutput;
  showSampleCount: boolean;
  loadContent: LoadFilePreview;
  onPreview: (path: string) => void;
}

function formatSampleCount(rows: RowEstimate | undefined): string {
  if (rows === undefined) {
    return '— samples';
  }
  const unit = rows.count === 1 ? 'sample' : 'samples';
  const count = rows.count.toLocaleString('en-US');
  if (rows.isEstimate) {
    return `~${count} ${unit}`;
  }
  return `${count} ${unit}`;
}

function sampleCountTitle(rows: RowEstimate | undefined): string | undefined {
  if (rows === undefined) {
    return 'Unknown sample count';
  }
  if (rows.isEstimate) {
    return 'Estimated from the start of the file';
  }
  return undefined;
}

export const FilesetFileSummaryRow: FC<FilesetFileSummaryRowProps> = ({
  workspace,
  filesetName,
  file,
  showSampleCount,
  loadContent,
  onPreview,
}) => {
  const preview = useQuery({
    ...filePreviewQueryOptions(workspace, filesetName, file.path, loadContent),
    enabled: showSampleCount && !isBinaryExtension(file.path),
  });
  let rows: RowEstimate | undefined;
  if (preview.data) {
    rows = estimateFileRows(preview.data, file.path, file.size);
  }

  return (
    <li className="flex min-h-10 items-center gap-2 px-3 py-2">
      <IconDocument size="16" className="shrink-0 text-secondary" aria-hidden="true" />
      <Text kind="label/regular/md" className="min-w-0 flex-1 [overflow-wrap:anywhere]">
        {file.path}
      </Text>
      {showSampleCount ? (
        <Text
          kind="label/regular/md"
          className="shrink-0 text-secondary tabular-nums"
          title={sampleCountTitle(rows)}
        >
          {formatSampleCount(rows)}
        </Text>
      ) : null}
      <Button
        kind="tertiary"
        size="tiny"
        aria-label={`Preview ${file.path}`}
        onClick={() => onPreview(file.path)}
      >
        <Eye size="16" aria-hidden="true" />
      </Button>
    </li>
  );
};
