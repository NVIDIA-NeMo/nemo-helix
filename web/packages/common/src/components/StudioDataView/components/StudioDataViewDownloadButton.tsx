// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  DownloadButton as KuiDownloadButton,
  type DownloadButtonFileContent,
  type DownloadButtonProps,
  type IntentionalAny,
  type PrepareDownloadContext,
} from '@nemo/common/src/components/DataView';
import { toCsvCell } from '@nemo/common/src/utils/download';
import { childrenToText } from '@nvidia/foundations-react-core/lib';
import type { JSX, ReactNode } from 'react';

const prepareCsvDownload = ({
  rows,
  columns,
}: PrepareDownloadContext<IntentionalAny>): DownloadButtonFileContent => {
  const dataColumns = columns.filter((column) => !column.columnDef.meta?._isPrebuiltColumn);
  const headers = dataColumns.map((column) =>
    toCsvCell(childrenToText(column.columnDef.header as ReactNode))
  );
  const dataRows = rows.map((row) =>
    dataColumns.map((column) => toCsvCell(row.getValue(column.id)))
  );
  return {
    content: [headers, ...dataRows].map((cells) => cells.join(',')).join('\n'),
    mimeType: 'text/csv;charset=utf-8;',
  };
};

/**
 * A button that downloads table data as a file. By default exports all visible rows as CSV.
 * Use `prepareDownload` to customize output format or row selection.
 */
export function StudioDataViewDownloadButton({
  prepareDownload = prepareCsvDownload,
  ...props
}: DownloadButtonProps): JSX.Element {
  return <KuiDownloadButton prepareDownload={prepareDownload} {...props} />;
}
