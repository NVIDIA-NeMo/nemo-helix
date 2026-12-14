// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { triggerDownload } from '@nemo/common/src/utils/file';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { SAFE_SYNTHESIZER_REPORT_URL } from '@studio/mocks/handlers/safeSynthesizer';
import { server } from '@studio/mocks/node';
import { DownloadReportButton } from '@studio/routes/SafeSynthesizerJobReportRoute/components/DownloadReportButton';
import { renderRoute } from '@studio/tests/util/render';
import { act, screen, waitFor } from '@testing-library/react';
import { delay, http, HttpResponse } from 'msw';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@nemo/common/src/utils/file', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/utils/file')>()),
  triggerDownload: vi.fn(),
}));

const pageActions = () => vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
const enabledIds = () =>
  pageActions()
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);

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

  it('offers the download in the command palette once the report loads', async () => {
    server.use(
      http.get(SAFE_SYNTHESIZER_REPORT_URL, () =>
        HttpResponse.text('<html></html>', { headers: { 'Content-Type': 'text/html' } })
      )
    );
    renderRoute(<DownloadReportButton workspace="default" jobName="job" enabled />);

    expect(enabledIds()).toEqual([]);
    await waitFor(() => expect(enabledIds()).toEqual(['report.download']));

    act(() =>
      pageActions()
        .find((a) => a.id === 'report.download')!
        .perform()
    );
    expect(triggerDownload).toHaveBeenCalledWith(expect.anything(), 'job-report.html');
  });
});
