// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { RunJob as AnonymizerJob } from '@nemo/sdk/generated/anonymizer/schema';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { AnonymizerJobActionsMenu } from '@studio/components/AnonymizerJobActionsMenu';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { renderRoute } from '@studio/tests/util/render';
import { act, screen } from '@testing-library/react';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

const pageActions = () => vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
const enabledIds = () =>
  pageActions()
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);

const renderMenu = (menu: React.ReactElement) =>
  renderRoute(undefined, {
    history: '/workspaces/default/anonymizer/my-job',
    routes: [{ path: ROUTES.workspace.anonymizerJob, element: menu }],
  });

const job = (status: HelixJobStatus) =>
  ({ name: 'my-job', workspace: 'default', status }) as unknown as AnonymizerJob;

describe('AnonymizerJobActionsMenu page commands', () => {
  it('offers Cancel on the details page while the job can be cancelled', async () => {
    renderMenu(<AnonymizerJobActionsMenu job={job(HelixJobStatus.active)} pageCommands />);

    expect(enabledIds()).toEqual(['job.cancel']);
    act(() => {
      pageActions()
        .find((a) => a.id === 'job.cancel')!
        .perform();
    });
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
  });

  it('offers nothing for a finished job or outside the details page', () => {
    const { unmount } = renderMenu(
      <AnonymizerJobActionsMenu job={job(HelixJobStatus.completed)} pageCommands />
    );
    expect(enabledIds()).toEqual([]);
    unmount();

    renderMenu(<AnonymizerJobActionsMenu job={job(HelixJobStatus.active)} />);
    expect(enabledIds()).toEqual([]);
  });
});
