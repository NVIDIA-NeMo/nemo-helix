// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { triggerDownload } from '@nemo/common/src/utils/file';
import { Download } from '@nemo/icons/icons';
import { useSafeSynthesizerDownloadJobResultEvaluationReport } from '@nemo/sdk/generated/safe-synthesizer/safe-synthesizer';
import { Button } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import type { FC } from 'react';

interface DownloadReportButtonProps {
  workspace: string;
  jobName: string;
  enabled: boolean;
}

export const DownloadReportButton: FC<DownloadReportButtonProps> = ({
  workspace,
  jobName,
  enabled,
}) => {
  const { data: report, isLoading } = useSafeSynthesizerDownloadJobResultEvaluationReport(
    workspace,
    jobName,
    { query: { enabled } }
  );
  const download = () => {
    if (report) {
      triggerDownload(report, `${jobName}-report.html`);
    }
  };

  usePageCommands([
    {
      id: 'report.download',
      title: 'Download report',
      keywords: ['export', 'html', 'save'],
      enabled: !!report,
      perform: download,
    },
  ]);

  if (isLoading) {
    return (
      <Button color="brand" disabled loading>
        <Download />
        Download Report
      </Button>
    );
  }
  if (!report) {
    return null;
  }
  return (
    <Button color="brand" onClick={download}>
      <Download />
      Download Report
    </Button>
  );
};
