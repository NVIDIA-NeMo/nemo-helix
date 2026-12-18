// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  AnonymizerRequest,
  RunJob as AnonymizerJob,
  EvaluateJobRequest,
  ModelConfig,
} from '@nemo/sdk/generated/anonymizer/schema';
import type { ModelEntity, ModelProvider } from '@nemo/sdk/generated/platform/schema';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { Button } from '@nvidia/foundations-react-core';
import { AnonymizerJobActionsMenu } from '@studio/components/AnonymizerJobActionsMenu';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import {
  ANONYMIZER_EVALUATE_JOBS_URL,
  anonymizerEvaluateJob,
} from '@studio/mocks/handlers/anonymizer';
import { listModelProvidersHandler, listModelsHandler } from '@studio/mocks/handlers/models';
import { server } from '@studio/mocks/node';
import {
  DEFAULT_MODEL_TIMEOUT_SECONDS,
  EVALUATE_ROLES,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import { getAnonymizerEvaluateJobRoute } from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute } from '@studio/tests/util/render';
import { act, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useNavigate } from 'react-router';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

const pageActions = () => vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
const enabledIds = () =>
  pageActions()
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);

const renderMenu = (menu: React.ReactElement) =>
  renderRoute(undefined, {
    history: '/workspaces/default/anonymizer/my-job',
    routes: [
      { path: ROUTES.workspace.anonymizerJob, element: menu },
      { path: ROUTES.workspace.anonymizerEvaluateJob, element: <LocationDisplay /> },
      { path: '/elsewhere', element: ELSEWHERE },
    ],
  });

const ELSEWHERE = 'Somewhere else';

const LeaveButton = () => {
  const navigate = useNavigate();
  return <Button onClick={() => navigate('/elsewhere')}>Leave</Button>;
};

const job = (status: HelixJobStatus, request?: Partial<AnonymizerRequest>) =>
  ({ name: 'my-job', workspace: 'default', status, spec: { request } }) as unknown as AnonymizerJob;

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

describe('AnonymizerJobActionsMenu Run evaluation', () => {
  const captureEvaluateRequest = () => {
    const captured: { request?: EvaluateJobRequest } = {};
    server.use(
      http.post(ANONYMIZER_EVALUATE_JOBS_URL, async ({ request }) => {
        captured.request = (await request.json()) as EvaluateJobRequest;
        return HttpResponse.json(anonymizerEvaluateJob('my-eval', 'my-job'));
      })
    );
    return captured;
  };

  const openEvaluationModal = async (runJob: AnonymizerJob) => {
    renderMenu(<AnonymizerJobActionsMenu job={runJob} includeRunEvaluation pageCommands />);
    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));
    await screen.findByRole('dialog');
  };

  const runModelConfigs: ModelConfig[] = [
    { alias: 'model-1', model: 'nvidia/validator', provider: 'default/nim' },
    { alias: 'judge', model: 'nvidia/evaluator', provider: 'default/nim' },
  ];
  const rewriteRun: Partial<AnonymizerRequest> = {
    model_configs: runModelConfigs,
    selected_models: {
      detection: { entity_validator: 'model-1' },
      rewrite: { evaluator: 'judge' },
    },
  };

  it('evaluates a completed run and opens the new evaluation', async () => {
    const captured = captureEvaluateRequest();
    await openEvaluationModal(job(HelixJobStatus.completed));
    const dialog = within(screen.getByRole('dialog'));

    expect(enabledIds()).toEqual(['job.evaluate']);
    await userEvent.click(dialog.getByRole('button', { name: 'Run Evaluation' }));

    expect(await screen.findByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
      getAnonymizerEvaluateJobRoute('default', 'my-eval')
    );
    expect(captured.request).toEqual({ spec: { job: 'my-job' } });
  });

  it("names the run's evaluator model as the default judge", async () => {
    await openEvaluationModal(job(HelixJobStatus.completed, rewriteRun));
    const dialog = within(screen.getByRole('dialog'));

    expect(dialog.getByRole('radio', { name: 'Same as the run (nvidia/evaluator)' })).toBeChecked();
  });

  it("falls back to the run's entity validator model without a rewrite evaluator", async () => {
    await openEvaluationModal(
      job(HelixJobStatus.completed, {
        model_configs: runModelConfigs,
        selected_models: { detection: { entity_validator: 'model-1' } },
      })
    );
    const dialog = within(screen.getByRole('dialog'));

    expect(dialog.getByRole('radio', { name: 'Same as the run (nvidia/validator)' })).toBeChecked();
  });

  it("falls back to the run's entity validator model when the rewrite evaluator is empty", async () => {
    await openEvaluationModal(
      job(HelixJobStatus.completed, {
        model_configs: runModelConfigs,
        selected_models: { detection: { entity_validator: 'model-1' }, rewrite: { evaluator: '' } },
      })
    );
    const dialog = within(screen.getByRole('dialog'));

    expect(dialog.getByRole('radio', { name: 'Same as the run (nvidia/validator)' })).toBeChecked();
  });

  it('names every judge model when the run picked its own for some evaluate roles', async () => {
    await openEvaluationModal(
      job(HelixJobStatus.completed, {
        model_configs: runModelConfigs,
        selected_models: {
          rewrite: { evaluator: 'model-1' },
          evaluate: { rewrite_judge: 'judge' },
        },
      })
    );
    const dialog = within(screen.getByRole('dialog'));

    expect(
      dialog.getByRole('radio', { name: 'Same as the run (nvidia/validator, nvidia/evaluator)' })
    ).toBeChecked();
  });

  const deferEvaluateResponse = () => {
    let respond: () => void = () => {};
    const responded = new Promise<void>((resolve) => {
      respond = resolve;
    });
    let handled: () => void = () => {};
    const requestHandled = new Promise<void>((resolve) => {
      handled = resolve;
    });
    server.use(
      http.post(ANONYMIZER_EVALUATE_JOBS_URL, async () => {
        await responded;
        handled();
        return HttpResponse.json(anonymizerEvaluateJob('my-eval', 'my-job'));
      })
    );
    return async () => {
      respond();
      await requestHandled;
    };
  };

  it('stays on the run when the modal is closed before the evaluation starts', async () => {
    const respond = deferEvaluateResponse();
    await openEvaluationModal(job(HelixJobStatus.completed));
    const dialog = within(screen.getByRole('dialog'));

    await userEvent.click(dialog.getByRole('button', { name: 'Run Evaluation' }));
    await userEvent.click(dialog.getByRole('button', { name: 'Cancel' }));
    await respond();

    expect(await screen.findByText('Evaluation started.')).toBeInTheDocument();
    expect(screen.queryByTestId(LOCATION_DISPLAY_TEST_ID)).not.toBeInTheDocument();
  });

  it('stays where the user went when they leave the run before the evaluation starts', async () => {
    const respond = deferEvaluateResponse();
    renderMenu(
      <>
        <AnonymizerJobActionsMenu job={job(HelixJobStatus.completed)} includeRunEvaluation />
        <LeaveButton />
      </>
    );
    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));
    const dialog = within(await screen.findByRole('dialog'));

    await userEvent.click(dialog.getByRole('button', { name: 'Run Evaluation' }));
    await userEvent.click(screen.getByRole('button', { name: 'Leave', hidden: true }));
    await respond();

    expect(await screen.findByText('Evaluation started.')).toBeInTheDocument();
    expect(screen.getByText(ELSEWHERE)).toBeInTheDocument();
    expect(screen.queryByTestId(LOCATION_DISPLAY_TEST_ID)).not.toBeInTheDocument();
  });

  it("judges with a picked model added to the run's model pool", async () => {
    const provider: ModelProvider = {
      workspace: 'default',
      name: 'nim',
      host_url: 'https://example.com',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
      served_models: [{ model_entity_id: 'default/meta-llama', served_model_name: 'meta/llama' }],
    };
    const model: ModelEntity = {
      id: 'meta-llama',
      name: 'meta-llama',
      workspace: 'default',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    server.use(listModelProvidersHandler([provider]), listModelsHandler([model]));
    const captured = captureEvaluateRequest();
    await openEvaluationModal(job(HelixJobStatus.completed, rewriteRun));
    const dialog = within(screen.getByRole('dialog'));

    await userEvent.click(dialog.getByRole('radio', { name: 'Choose a model' }));
    await userEvent.click(await dialog.findByTestId('model-select-v2-trigger'));
    await userEvent.click(await screen.findByRole('menuitem', { name: 'meta-llama' }));
    await userEvent.click(dialog.getByRole('button', { name: 'Run Evaluation' }));

    expect(await screen.findByTestId(LOCATION_DISPLAY_TEST_ID)).toBeInTheDocument();
    expect(captured.request).toEqual({
      spec: {
        job: 'my-job',
        model_configs: [
          {
            alias: 'judge-2',
            model: 'meta/llama',
            provider: 'default/nim',
            inference_parameters: expect.objectContaining({
              timeout: DEFAULT_MODEL_TIMEOUT_SECONDS,
            }),
          },
        ],
        selected_models: {
          evaluate: Object.fromEntries(EVALUATE_ROLES.map((role) => [role, 'judge-2'])),
        },
      },
    });
  });

  it('asks for a model before judging with a picked one', async () => {
    const captured = captureEvaluateRequest();
    await openEvaluationModal(job(HelixJobStatus.completed, rewriteRun));
    const dialog = within(screen.getByRole('dialog'));

    await userEvent.click(dialog.getByRole('radio', { name: 'Choose a model' }));
    await userEvent.click(dialog.getByRole('button', { name: 'Run Evaluation' }));

    expect(await dialog.findByRole('status')).toHaveTextContent('Select a model');
    expect(captured.request).toBeUndefined();
  });

  it('asks the service to also score detection validity', async () => {
    const captured = captureEvaluateRequest();
    await openEvaluationModal(job(HelixJobStatus.completed));
    const dialog = within(screen.getByRole('dialog'));

    await userEvent.click(dialog.getByRole('checkbox', { name: 'Also score detection validity' }));
    await userEvent.click(dialog.getByRole('button', { name: 'Run Evaluation' }));

    expect(await screen.findByTestId(LOCATION_DISPLAY_TEST_ID)).toBeInTheDocument();
    expect(captured.request).toEqual({
      spec: { job: 'my-job', config: { compute_detection_validity: true } },
    });
  });

  it('does not offer Run evaluation before the run completes', () => {
    renderMenu(
      <AnonymizerJobActionsMenu
        job={job(HelixJobStatus.active)}
        includeRunEvaluation
        pageCommands
      />
    );

    expect(enabledIds()).toEqual(['job.cancel']);
    expect(screen.queryByRole('button', { name: 'Run Evaluation' })).not.toBeInTheDocument();
  });

  it('does not offer Run evaluation outside the details page', () => {
    renderMenu(<AnonymizerJobActionsMenu job={job(HelixJobStatus.completed)} includeViewDetails />);

    expect(screen.getByTestId('quick-actions-menu-trigger')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Run Evaluation' })).not.toBeInTheDocument();
  });
});
