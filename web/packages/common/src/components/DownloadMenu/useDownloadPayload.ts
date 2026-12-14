// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  type DownloadFormat,
  type DownloadPayload,
  downloadPayload,
} from '@nemo/common/src/utils/download';
import { useState } from 'react';

/** Every format a download offers, with its menu label and default description. */
export const DOWNLOAD_FORMATS: { format: DownloadFormat; label: string; description: string }[] = [
  { format: 'json', label: 'JSON', description: 'Full record with details and overall scores' },
  { format: 'jsonl', label: 'JSONL', description: 'One result per line, for scripts and datasets' },
  { format: 'csv', label: 'CSV', description: 'Results as a table, for spreadsheets' },
];

/**
 * Downloads a payload in one format, toasting when there is nothing to save or it fails. Shared
 * by `DownloadMenu` and anything else that offers the same download, such as palette commands.
 */
export const useDownloadPayload = () => {
  const toast = useToast();
  const [isDownloading, setIsDownloading] = useState(false);

  const download = async (
    getData: () => DownloadPayload | Promise<DownloadPayload>,
    fileName: string,
    format: DownloadFormat
  ) => {
    setIsDownloading(true);
    try {
      if (!downloadPayload(await getData(), fileName, format)) {
        toast.warning('There are no results to download.');
      }
    } catch (error) {
      toast.error(
        `Failed to download: ${error instanceof Error ? error.message : 'Unknown error'}`
      );
    } finally {
      setIsDownloading(false);
    }
  };

  return { download, isDownloading };
};
