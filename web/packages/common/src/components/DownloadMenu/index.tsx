// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ActionsMenu } from '@nemo/common/src/components/ActionsMenu';
import {
  DOWNLOAD_FORMATS,
  useDownloadPayload,
} from '@nemo/common/src/components/DownloadMenu/useDownloadPayload';
import type { DownloadFormat, DownloadPayload } from '@nemo/common/src/utils/download';
import { Download } from '@nemo/icons/icons';
import type { FC } from 'react';

interface DownloadMenuProps {
  /** File name without an extension. */
  fileName: string;
  /** Resolves the data at click time, so a page can fetch anything it does not already hold. */
  getData: () => DownloadPayload | Promise<DownloadPayload>;
  disabled?: boolean;
  label?: string;
  /** Overrides the default description of what each format contains. */
  descriptions?: Partial<Record<DownloadFormat, string>>;
}

/** A "Download" menu offering the given data as JSON, JSONL, or CSV. */
export const DownloadMenu: FC<DownloadMenuProps> = ({
  fileName,
  getData,
  disabled,
  label = 'Download',
  descriptions,
}) => {
  const { download, isDownloading } = useDownloadPayload();

  return (
    <ActionsMenu
      label={isDownloading ? 'Downloading…' : label}
      icon={<Download />}
      kind="secondary"
      disabled={disabled || isDownloading}
      ariaLabel="Download results"
      data-testid="download-menu"
      actions={DOWNLOAD_FORMATS.map(({ format, label, description }) => ({
        label,
        description: descriptions?.[format] ?? description,
        onSelect: () => void download(getData, fileName, format),
      }))}
    />
  );
};
