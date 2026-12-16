// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { downloadPayload } from '@nemo/common/src/utils/download';
import { getCustomizationListJobTemplatesQueryKey } from '@nemo/sdk/generated/customizer/customization-job-templates';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { customizationJob1 } from '@studio/mocks/customizer/customization-jobs';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { server } from '@studio/mocks/node';
import { DetailActions } from '@studio/routes/CustomizationJobDetailsRoute/DetailActions';
import { getNewCustomizationFormRoute } from '@studio/routes/utils';
import { mockUseNavigate, mockUseParams } from '@studio/tests/util/mockUseParams';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { CustomizationBackend } from '@studio/util/customizationBackend';
import { QueryClient } from '@tanstack/react-query';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@nemo/common/src/utils/download', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/utils/download')>()),
  downloadPayload: vi.fn(() => true),
}));

const pageActions = () => vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
const enabledIds = () =>
  pageActions()
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);

describe('DetailActions', () => {
  beforeEach(() => {
    mockUseNavigate();
    mockUseParams({
      [ROUTE_PARAMS.workspace]: workspace1.name,
      [ROUTE_PARAMS.customizationJobName]: customizationJob1.name,
    });
  });
  it('should render cancel button when status is cancellable', () => {
    render(
      <TestProviders>
        <DetailActions
          status={HelixJobStatus.created}
          backend={CustomizationBackend.automodel}
          name={customizationJob1.name}
        />
      </TestProviders>
    );
    expect(screen.getByRole('menuitem', { name: 'Cancel Job' })).toBeEnabled();
  });
  it('should not render an evaluate button even when status is launchable', () => {
    render(
      <TestProviders>
        <DetailActions
          status={HelixJobStatus.completed}
          backend={CustomizationBackend.automodel}
          name={customizationJob1.name}
        />
      </TestProviders>
    );
    expect(screen.queryByRole('button', { name: 'Evaluate' })).not.toBeInTheDocument();
  });
  describe('cancel confirmation', () => {
    const cancelUrl = `${PLATFORM_BASE_URL}/apis/customization/v2/workspaces/:workspace/:backend/jobs/:name/cancel`;

    const openDialog = async () => {
      const user = userEvent.setup();
      render(
        <TestProviders>
          <DetailActions
            status={HelixJobStatus.active}
            backend={CustomizationBackend.unsloth}
            name={customizationJob1.name}
          />
        </TestProviders>
      );
      await user.click(screen.getByRole('menuitem', { name: 'Cancel Job' }));
      const dialog = await screen.findByRole('dialog');
      return { user, dialog };
    };

    it('asks before cancelling, then cancels through the job backend', async () => {
      const backends: string[] = [];
      server.use(
        http.post(cancelUrl, ({ params }) => {
          backends.push(String(params.backend));
          return HttpResponse.json(customizationJob1);
        })
      );

      const { user, dialog } = await openDialog();

      expect(
        within(dialog).getByText(`Cancel customization job '${customizationJob1.name}'?`)
      ).toBeInTheDocument();
      expect(backends).toEqual([]);

      await user.click(within(dialog).getByRole('button', { name: 'Cancel Customization Job' }));

      expect(await screen.findByTestId('mock-toast-success')).toHaveTextContent(
        'Job cancelled successfully.'
      );
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(backends).toEqual([CustomizationBackend.unsloth]);
    });

    it('closes and shows the API detail as an error toast when cancelling fails', async () => {
      server.use(
        http.post(cancelUrl, () =>
          HttpResponse.json({ detail: 'Job is already finishing' }, { status: 409 })
        )
      );

      const { user, dialog } = await openDialog();
      await user.click(within(dialog).getByRole('button', { name: 'Cancel Customization Job' }));

      expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(
        'Job is already finishing'
      );
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    });
  });
  it.each([
    HelixJobStatus.cancelling,
    HelixJobStatus.cancelled,
    HelixJobStatus.error, // Platform uses 'error' instead of 'failed'
    HelixJobStatus.completed,
  ])('should render nothing when status is %s', (status) => {
    render(
      <TestProviders>
        <DetailActions
          status={status}
          backend={CustomizationBackend.automodel}
          name={customizationJob1.name}
        />
      </TestProviders>
    );
    expect(screen.queryByRole('menuitem', { name: 'Cancel Job' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Evaluate' })).not.toBeInTheDocument();
  });
  it.each([HelixJobStatus.queued, HelixJobStatus.paused])(
    'should render the cancel item when status is %s',
    (status) => {
      render(
        <TestProviders>
          <DetailActions
            status={status}
            backend={CustomizationBackend.automodel}
            name={customizationJob1.name}
          />
        </TestProviders>
      );
      expect(screen.getByRole('menuitem', { name: 'Cancel Job' })).toBeEnabled();
    }
  );

  describe('save as template', () => {
    const openModal = async () => {
      const user = userEvent.setup();
      render(
        <TestProviders>
          <DetailActions
            status={HelixJobStatus.completed}
            backend={CustomizationBackend.automodel}
            name={customizationJob1.name}
            job={customizationJob1}
          />
        </TestProviders>
      );
      await user.click(screen.getByRole('menuitem', { name: 'Save as template' }));
      return user;
    };

    it('sits with Clone, which is the other way to start from this job', async () => {
      render(
        <TestProviders>
          <DetailActions
            status={HelixJobStatus.completed}
            backend={CustomizationBackend.automodel}
            name={customizationJob1.name}
            job={customizationJob1}
          />
        </TestProviders>
      );

      expect(screen.getByRole('menuitem', { name: 'Clone' })).toBeInTheDocument();
      expect(screen.getByRole('menuitem', { name: 'Save as template' })).toBeInTheDocument();
    });

    it('holds back a name that is not a valid entity name', async () => {
      const user = await openModal();

      await user.type(await screen.findByRole('textbox', { name: /name/i }), 'Not A Name');
      await user.tab();

      expect(await screen.findByText(/try "not-a-name"/i)).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
    });

    it('opens with empty fields after a previous edit', async () => {
      const user = await openModal();

      await user.type(await screen.findByRole('textbox', { name: /name/i }), 'first-try');
      await user.click(screen.getByRole('button', { name: 'Cancel' }));
      await user.click(screen.getByRole('menuitem', { name: 'Save as template' }));

      // A long-lived instance would reopen carrying the last name typed into it.
      expect(await screen.findByRole('textbox', { name: /name/i })).toHaveValue('');
    });

    it('invalidates the template list so a later visit does not show a stale one', async () => {
      server.use(
        http.post(
          `${PLATFORM_BASE_URL}/apis/customization/v2/workspaces/:workspace/job-templates`,
          () => HttpResponse.json({ id: 'tpl-new', name: 'my-recipe' }, { status: 201 })
        )
      );
      // On the cache, not a refetch: nothing observes the list here, so invalidation
      // marks it stale — which is what makes the start page refetch when it next mounts.
      const invalidate = vi.spyOn(QueryClient.prototype, 'invalidateQueries');

      const user = await openModal();
      await user.type(await screen.findByRole('textbox', { name: /name/i }), 'my-recipe');
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() =>
        expect(invalidate).toHaveBeenCalledWith(
          expect.objectContaining({
            queryKey: getCustomizationListJobTemplatesQueryKey(workspace1.name),
          })
        )
      );
      invalidate.mockRestore();
    });
  });

  describe('palette commands', () => {
    it('offers Clone, Save as template and metric downloads for a finished job, without Cancel', async () => {
      const navigate = vi.fn();
      mockUseNavigate(navigate);
      render(
        <TestProviders>
          <DetailActions
            status={HelixJobStatus.completed}
            backend={CustomizationBackend.automodel}
            name={customizationJob1.name}
            job={customizationJob1}
          />
        </TestProviders>
      );

      expect(enabledIds()).toEqual([
        'customization.clone',
        'customization.save-template',
        'customization.download-json',
        'customization.download-jsonl',
        'customization.download-csv',
      ]);

      await act(async () => {
        pageActions()
          .find((a) => a.id === 'customization.download-csv')!
          .perform();
      });
      expect(downloadPayload).toHaveBeenCalledWith(
        expect.anything(),
        `${customizationJob1.name}-metrics`,
        'csv'
      );

      act(() =>
        pageActions()
          .find((a) => a.id === 'customization.clone')!
          .perform()
      );

      expect(navigate).toHaveBeenCalledWith(getNewCustomizationFormRoute(workspace1.name), {
        state: { cloneFromJob: customizationJob1 },
      });
    });

    it('offers Cancel for a running job and opens the same confirmation', async () => {
      render(
        <TestProviders>
          <DetailActions
            status={HelixJobStatus.active}
            backend={CustomizationBackend.unsloth}
            name={customizationJob1.name}
          />
        </TestProviders>
      );

      expect(enabledIds()).toEqual(['customization.clone', 'customization.cancel']);

      act(() =>
        pageActions()
          .find((a) => a.id === 'customization.cancel')!
          .perform()
      );

      expect(
        within(await screen.findByRole('dialog')).getByText(
          `Cancel customization job '${customizationJob1.name}'?`
        )
      ).toBeInTheDocument();
    });

    it('withholds Cancel while the backend is unknown, like the disabled menu item', () => {
      render(
        <TestProviders>
          <DetailActions status={HelixJobStatus.active} name={customizationJob1.name} />
        </TestProviders>
      );

      expect(enabledIds()).toEqual(['customization.clone']);
    });
  });
});
