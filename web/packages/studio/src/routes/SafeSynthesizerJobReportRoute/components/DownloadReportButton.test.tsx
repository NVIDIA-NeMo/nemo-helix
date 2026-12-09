// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { SAFE_SYNTHESIZER_REPORT_URL } from '@studio/mocks/handlers/safeSynthesizer';
import { server } from '@studio/mocks/node';
import { DownloadReportButton } from '@studio/routes/SafeSynthesizerJobReportRoute/components/DownloadReportButton';
import { renderRoute } from '@studio/tests/util/render';
import { screen, waitFor } from '@testing-library/react';
import { delay, http, HttpResponse } from 'msw';

describe('DownloadReportButton', () => {
  it('shows a disabled button while the report loads, then enables it', async () => {
    server.use(
      http.get(SAFE_SYNTHESIZER_REPORT_URL, async () => {
        await delay(50);
        return new HttpResponse('<html></html>', { headers: { 'Content-Type': 'text/html' } });
      })
    );
    renderRoute(<DownloadReportButton workspace="default" jobName="job" enabled />);

    expect(screen.getByRole('button', { name: /Download Report/ })).toBeDisabled();
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /Download Report/ })).toBeEnabled()
    );
  });

  it('renders nothing when the report is missing', async () => {
    server.use(
      http.get(SAFE_SYNTHESIZER_REPORT_URL, () =>
        HttpResponse.json({ detail: 'Result not found' }, { status: 404 })
      )
    );
    renderRoute(<DownloadReportButton workspace="default" jobName="job" enabled />);

    await waitFor(() => expect(screen.queryByRole('button')).not.toBeInTheDocument());
  });
});
