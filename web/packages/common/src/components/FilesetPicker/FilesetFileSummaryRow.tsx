// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetFileSummaryFile } from '@nemo/common/src/components/FilesetPicker/types';
import { Eye, IconDocument } from '@nemo/icons/icons';
import { Button, Text } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

interface FilesetFileSummaryRowProps {
  file: FilesetFileSummaryFile;
  showSampleCount: boolean;
  onPreview?: (path: string) => void;
}

function formatSampleCount(count: number | undefined): string {
  if (count === undefined) {
    return '— samples';
  }
  return `${count.toLocaleString('en-US')} ${count === 1 ? 'sample' : 'samples'}`;
}

export const FilesetFileSummaryRow: FC<FilesetFileSummaryRowProps> = ({
  file,
  showSampleCount,
  onPreview,
}) => (
  <li className="flex min-h-10 items-center gap-2 px-3 py-2">
    <IconDocument size="16" className="shrink-0 text-secondary" aria-hidden="true" />
    <Text kind="label/regular/md" className="min-w-0 flex-1 [overflow-wrap:anywhere]">
      {file.path}
    </Text>
    {showSampleCount ? (
      <Text
        kind="label/regular/md"
        className="shrink-0 text-secondary tabular-nums"
        title={file.sampleCount === undefined ? 'Unknown sample count' : undefined}
      >
        {formatSampleCount(file.sampleCount)}
      </Text>
    ) : null}
    {onPreview ? (
      <Button
        kind="tertiary"
        size="tiny"
        aria-label={`Preview ${file.path}`}
        onClick={() => onPreview(file.path)}
      >
        <Eye size="16" aria-hidden="true" />
      </Button>
    ) : null}
  </li>
);
