// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import {
  type DatasetBindings,
  EVALUATION_FORM_DEFAULTS,
  NEW_CONFIG,
} from '@studio/components/evaluation/EvalWizard/types';
import {
  evaluationDatasetName,
  useCreateEvaluation,
} from '@studio/components/evaluation/ModelEvaluationWizard/useCreateEvaluation';
import { server } from '@studio/mocks/node';
import { renderRoute } from '@studio/tests/util/render';
import { fireEvent, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const message = `Evaluation rejected: ${'Please check the dataset and model configuration. '.repeat(8)}End of server message.`;
const bindings: DatasetBindings = {
  messagesColumn: null,
  input: '{{item.input}}',
  reference: '{{item.reference}}',
  context: null,
  inputPath: 'input',
  referencePath: 'reference',
};

function SubmitEvaluation() {
  const { createEvaluation } = useCreateEvaluation();
  return (
    <button
      onClick={() =>
        createEvaluation(
          {
            ...EVALUATION_FORM_DEFAULTS,
            configSource: 'saved-config',
            model: `${DEFAULT_WORKSPACE}/test-model`,
          },
          bindings
        )
      }
    >
      Run Evaluation
    </button>
  );
}

describe('model evaluation submit errors', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each(
    [400, 422, 500].flatMap((status) =>
      ['detail', 'message', 'text', 'validation'].map((format) => ({ status, format }))
    )
  )('shows the full $format response for HTTP $status', async ({ status, format }) => {
    const errorLog = vi.spyOn(console, 'error').mockImplementation(() => {});
    server.use(
      http.post('*/apis/evals/v2/workspaces/:workspace/evaluate/jobs', () => {
        if (format === 'text') {
          return HttpResponse.text(message, { status });
        }
        if (format === 'validation') {
          return HttpResponse.json(
            { detail: [{ msg: message, type: 'value_error', loc: ['body', 'model'] }] },
            { status }
          );
        }
        return HttpResponse.json({ [format]: message }, { status });
      })
    );
    renderRoute(undefined, {
      history: `/studio/workspaces/${DEFAULT_WORKSPACE}/evaluation/new`,
      routes: [
        { path: '/studio/workspaces/:workspace/evaluation/new', element: <SubmitEvaluation /> },
      ],
    });

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    expect(
      await screen.findByText(format === 'validation' ? `model: ${message}` : message)
    ).toBeVisible();
    expect(screen.queryByText(/Request failed with status code/)).not.toBeInTheDocument();
    expect(errorLog).toHaveBeenCalledWith(
      `ModelEvaluationWizard: ${format === 'validation' ? 'model: ' : ''}${message}`
    );
  });
});

describe('model evaluation submit body', () => {
  function SubmitWithJudge({ judgeModel }: { judgeModel: string }) {
    const { createEvaluation } = useCreateEvaluation();
    return (
      <button
        onClick={() =>
          createEvaluation(
            {
              ...EVALUATION_FORM_DEFAULTS,
              configSource: 'saved-config',
              model: `${DEFAULT_WORKSPACE}/test-model`,
              body: { ...EVALUATION_FORM_DEFAULTS.body, judgeModel },
            },
            bindings
          )
        }
      >
        Run Evaluation
      </button>
    );
  }

  it.each([`${DEFAULT_WORKSPACE}/judge-model`, 'other-workspace/judge-model'])(
    'sends the target and the judge %s as workspace/name refs for the server to resolve',
    async (judgeModel) => {
      let body:
        | { spec: { target: unknown; metrics: { payload: { metric: { model?: unknown } } }[] } }
        | undefined;
      server.use(
        http.post('*/apis/evals/v2/workspaces/:workspace/evaluate/jobs', async ({ request }) => {
          body = (await request.json()) as typeof body;
          return HttpResponse.json(
            { name: 'eval-job', workspace: DEFAULT_WORKSPACE },
            { status: 201 }
          );
        })
      );
      renderRoute(undefined, {
        history: `/studio/workspaces/${DEFAULT_WORKSPACE}/evaluation/new`,
        routes: [
          {
            path: '/studio/workspaces/:workspace/evaluation/new',
            element: <SubmitWithJudge judgeModel={judgeModel} />,
          },
          // Where a successful submit navigates.
          { path: '*', element: <div /> },
        ],
      });

      await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

      await vi.waitFor(() => expect(body).toBeDefined());
      expect(body?.spec.target).toBe(`${DEFAULT_WORKSPACE}/test-model`);
      const judges = body?.spec.metrics.filter(
        (metric) => metric.payload.metric.model !== undefined
      );
      expect(judges?.map((metric) => metric.payload.metric.model)).toEqual([judgeModel]);
    }
  );
});

function SubmitAdapterEvaluation({ model }: { model: string }) {
  const { createEvaluation } = useCreateEvaluation(model);
  return (
    <button
      onClick={() =>
        createEvaluation(
          { ...EVALUATION_FORM_DEFAULTS, configSource: 'saved-config', model },
          bindings
        )
      }
    >
      Run Evaluation
    </button>
  );
}

describe('model evaluation target', () => {
  const adapterValue = `${DEFAULT_WORKSPACE}/test-model::my-lora`;

  const renderAt = (model: string) =>
    renderRoute(undefined, {
      history: `/studio/workspaces/${DEFAULT_WORKSPACE}/evaluation/new`,
      routes: [
        {
          path: '/studio/workspaces/:workspace/evaluation/new',
          element: <SubmitAdapterEvaluation model={model} />,
        },
        // A successful submit navigates to the new run; the destination only has
        // to exist for the router, since the assertions are on what was posted.
        { path: '/workspaces/:workspace/evaluation/results/:id', element: <div /> },
      ],
    });

  const submitted = () => {
    const specs: Record<string, unknown>[] = [];
    server.use(
      http.get('*/apis/models/v2/workspaces/:workspace/models/:name', ({ params }) =>
        HttpResponse.json({
          name: 'test-model',
          workspace: params.workspace,
          // Deliberately no `model_providers`: an adapter rides whatever serves
          // its base model, so the target must not depend on one being listed.
          adapters: [{ name: 'my-lora', workspace: 'adapter-ws' }],
        })
      ),
      http.post('*/apis/evals/v2/workspaces/:workspace/evaluate/jobs', async ({ request }) => {
        const body = (await request.json()) as { name: string; spec: Record<string, unknown> };
        specs.push(body.spec);
        return HttpResponse.json({ name: body.name });
      })
    );
    return specs;
  };

  it('targets an adapter inline, routed on its base model', async () => {
    const specs = submitted();
    renderAt(adapterValue);

    await userEvent.click(await screen.findByRole('button', { name: 'Run Evaluation' }));

    await vi.waitFor(() => expect(specs).toHaveLength(1));
    // A ref cannot name an adapter, so this one target stays inline.
    // Routed on the base model, with the composite in the model field -- the
    // same addressing chat uses, so the adapter inherits the base VM's
    // middleware and the run is attributed to the adapter, not to its base.
    expect(specs[0].target).toEqual({
      url: expect.stringContaining(`/workspaces/${DEFAULT_WORKSPACE}/model/test-model/-/v1`),
      name: 'test-model&adapters/adapter-ws/my-lora',
    });
  });

  it("routes on the base model's own workspace, not the page's", async () => {
    const specs = submitted();
    renderAt('other-ws/test-model::my-lora');

    await userEvent.click(await screen.findByRole('button', { name: 'Run Evaluation' }));

    await vi.waitFor(() => expect(specs).toHaveLength(1));
    // The gateway finds the base VirtualModel by the URL's workspace, so routing
    // on the page's would miss it -- or reach a same-named model there instead.
    expect(specs[0].target).toEqual({
      url: expect.stringContaining('/workspaces/other-ws/model/test-model/-/v1'),
      name: 'test-model&adapters/adapter-ws/my-lora',
    });
  });
});

describe('model evaluation experiment publishing', () => {
  const EXPERIMENT = { id: 'experiment-id', name: 'model-sweep', workspace: DEFAULT_WORKSPACE };

  interface Captured {
    evaluation?: { name: string; experiment_ids: string[]; dataset_name: string };
    job?: { spec: { publication?: { intake?: Record<string, unknown> } } };
    deleted: string[];
    evaluationCount: number;
    jobCount: number;
  }

  /** Stubs the experiment lookup, evaluation create/delete, and the job; returns what they saw. */
  function stubBackend({ jobStatus = 201 }: { jobStatus?: number } = {}): Captured {
    const captured: Captured = { deleted: [], evaluationCount: 0, jobCount: 0 };
    server.use(
      http.get('*/apis/intake/v2/workspaces/:workspace/experiments/:name', () =>
        HttpResponse.json(EXPERIMENT)
      ),
      http.post('*/apis/intake/v2/workspaces/:workspace/evaluations', async ({ request }) => {
        captured.evaluationCount += 1;
        captured.evaluation = (await request.json()) as Captured['evaluation'];
        return HttpResponse.json({ id: 'evaluation-id', ...captured.evaluation }, { status: 201 });
      }),
      http.delete('*/apis/intake/v2/workspaces/:workspace/evaluations/:name', ({ params }) => {
        captured.deleted.push(String(params.name));
        return new HttpResponse(null, { status: 204 });
      }),
      http.post('*/apis/evals/v2/workspaces/:workspace/evaluate/jobs', async ({ request }) => {
        captured.jobCount += 1;
        captured.job = (await request.json()) as Captured['job'];
        return jobStatus === 201
          ? HttpResponse.json({ name: 'eval-job', workspace: DEFAULT_WORKSPACE }, { status: 201 })
          : HttpResponse.json({ detail: 'job rejected' }, { status: jobStatus });
      })
    );
    return captured;
  }

  function SubmitWithExperiment({
    experiment,
    newConfig = false,
  }: {
    experiment: string;
    newConfig?: boolean;
  }) {
    const { createEvaluation } = useCreateEvaluation();
    return (
      <button
        onClick={() =>
          createEvaluation(
            {
              ...EVALUATION_FORM_DEFAULTS,
              name: 'fresh-config',
              configSource: newConfig ? NEW_CONFIG : 'saved-config',
              model: `${DEFAULT_WORKSPACE}/test-model`,
              dataset: `${DEFAULT_WORKSPACE}/qa-data#questions.jsonl`,
              experiment,
            },
            bindings
          )
        }
      >
        Run Evaluation
      </button>
    );
  }

  const renderSubmit = (experiment: string, newConfig = false) =>
    renderRoute(undefined, {
      history: `/studio/workspaces/${DEFAULT_WORKSPACE}/evaluation/new`,
      routes: [
        {
          path: '/studio/workspaces/:workspace/evaluation/new',
          element: <SubmitWithExperiment experiment={experiment} newConfig={newConfig} />,
        },
        // Where a successful submit navigates.
        { path: '*', element: <div /> },
      ],
    });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('creates the run in the chosen experiment and publishes the job under it, with no agent name', async () => {
    const captured = stubBackend();
    renderSubmit('model-sweep');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    await vi.waitFor(() => expect(captured.job).toBeDefined());
    expect(captured.evaluation?.experiment_ids).toEqual(['experiment-id']);
    // The dataset's fileset names the evaluation's dataset, without the file inside it.
    expect(captured.evaluation?.dataset_name).toBe('qa-data');
    // Publishes under exactly the evaluation that was just created. A model target names no agent,
    // and the job derives its identity from the model, so none is sent.
    expect(captured.job?.spec.publication).toEqual({
      intake: { evaluation_name: captured.evaluation?.name },
    });
    expect(captured.deleted).toEqual([]);
  });

  it('creates one evaluation and one job when submit is clicked twice in a row', async () => {
    const captured = stubBackend();
    renderSubmit('model-sweep');

    // Two clicks in the same tick, before any request has had a chance to resolve.
    const button = screen.getByRole('button', { name: 'Run Evaluation' });
    fireEvent.click(button);
    fireEvent.click(button);

    // Waiting on the success toast also lets the submit finish inside the test's act scope.
    expect(await screen.findByText('Evaluation job created')).toBeVisible();
    // The job mutation is not pending while the evaluation is being written, so without a guard
    // of its own the second click would write a second evaluation and start a second run.
    expect(captured.evaluationCount).toBe(1);
    expect(captured.jobCount).toBe(1);
  });

  it('publishes nowhere when no experiment is chosen', async () => {
    const captured = stubBackend();
    let evaluationCreated = false;
    server.use(
      http.post('*/apis/intake/v2/workspaces/:workspace/evaluations', () => {
        evaluationCreated = true;
        return HttpResponse.json({}, { status: 201 });
      })
    );
    renderSubmit('');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    await vi.waitFor(() => expect(captured.job).toBeDefined());
    expect(captured.job?.spec.publication).toBeUndefined();
    expect(evaluationCreated).toBe(false);
  });

  it('removes the evaluation it made when the job is rejected', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const captured = stubBackend({ jobStatus: 422 });
    renderSubmit('model-sweep');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    expect(await screen.findByText('job rejected')).toBeVisible();
    // No run exists, so the evaluation made for it must not stay behind in the experiment.
    expect(captured.deleted).toEqual([captured.evaluation?.name]);
  });

  it('removes an evaluation Intake stored even though the create request failed', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const captured = stubBackend();
    server.use(
      http.post('*/apis/intake/v2/workspaces/:workspace/evaluations', async ({ request }) => {
        // Stored, but the response is an error (e.g. its follow-up lookup failed).
        captured.evaluation = (await request.json()) as Captured['evaluation'];
        return HttpResponse.json({ detail: 'lookup failed' }, { status: 500 });
      })
    );
    renderSubmit('model-sweep');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    expect(
      await screen.findByText(/Could not add the run to experiment "model-sweep"/)
    ).toBeVisible();
    // The name was chosen before the request, so the cleanup can remove what was stored.
    expect(captured.job).toBeUndefined();
    expect(captured.deleted).toEqual([captured.evaluation?.name]);
  });

  it('does not remove an existing evaluation when the create request conflicts', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const captured = stubBackend();
    server.use(
      http.post('*/apis/intake/v2/workspaces/:workspace/evaluations', () =>
        HttpResponse.json({ detail: 'already exists' }, { status: 409 })
      )
    );
    renderSubmit('model-sweep');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    expect(
      await screen.findByText(/Could not add the run to experiment "model-sweep"/)
    ).toBeVisible();
    expect(captured.job).toBeUndefined();
    expect(captured.deleted).toEqual([]);
  });

  it('keeps the evaluation when the job request fails in a way that may have created the job', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const captured = stubBackend({ jobStatus: 503 });
    renderSubmit('model-sweep');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    expect(await screen.findByText('job rejected')).toBeVisible();
    // A 5xx can follow a job that was created, and that job publishes into this evaluation.
    expect(captured.job).toBeDefined();
    expect(captured.deleted).toEqual([]);
  });

  it('keeps the evaluation when the job request conflicts with a job it already created', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const captured = stubBackend({ jobStatus: 409 });
    // A saved configuration: a 409 here is about the job, not about a configuration name.
    renderSubmit('model-sweep');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    expect(await screen.findByText('job rejected')).toBeVisible();
    // The job name is unique to this submit, so a conflict means that job exists and publishes here.
    expect(captured.job).toBeDefined();
    expect(captured.deleted).toEqual([]);
  });

  it('keeps the evaluation when the job response never arrives', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const captured = stubBackend();
    server.use(
      http.post('*/apis/evals/v2/workspaces/:workspace/evaluate/jobs', () => HttpResponse.error())
    );
    renderSubmit('model-sweep');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    await vi.waitFor(() => expect(captured.evaluation).toBeDefined());
    // Let the failed request settle, then check nothing was removed.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(captured.deleted).toEqual([]);
  });

  it('does not save a new configuration when the experiment no longer exists', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const captured = stubBackend();
    let filesetCreated = false;
    server.use(
      http.get('*/apis/intake/v2/workspaces/:workspace/experiments/:name', () =>
        HttpResponse.json({ detail: 'not found' }, { status: 404 })
      ),
      http.post('*/apis/files/v2/workspaces/:workspace/filesets', () => {
        filesetCreated = true;
        return HttpResponse.json({}, { status: 201 });
      })
    );
    renderSubmit('model-sweep', true);

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    expect(
      await screen.findByText(/Could not add the run to experiment "model-sweep"/)
    ).toBeVisible();
    // Nothing persisted, so clearing the experiment and retrying is not met by a 409 on the fileset.
    expect(filesetCreated).toBe(false);
    expect(captured.job).toBeUndefined();
  });

  it('does not start the job when the experiment no longer exists', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const captured = stubBackend();
    server.use(
      http.get('*/apis/intake/v2/workspaces/:workspace/experiments/:name', () =>
        HttpResponse.json({ detail: 'not found' }, { status: 404 })
      )
    );
    renderSubmit('model-sweep');

    await userEvent.click(screen.getByRole('button', { name: 'Run Evaluation' }));

    expect(
      await screen.findByText(/Could not add the run to experiment "model-sweep"/)
    ).toBeVisible();
    expect(captured.job).toBeUndefined();
  });
});

describe('evaluationDatasetName', () => {
  it.each([
    [`${DEFAULT_WORKSPACE}/qa-data#questions.jsonl`, 'qa-data'],
    ['qa-data#questions.jsonl', 'qa-data'],
    ['other-workspace/qa-data#questions.jsonl', 'other-workspace/qa-data'],
  ])('names %s as %s', (dataset, expected) => {
    expect(evaluationDatasetName(dataset, DEFAULT_WORKSPACE, 'config')).toBe(expected);
  });

  it('falls back to the configuration name without a dataset', () => {
    expect(evaluationDatasetName(null, DEFAULT_WORKSPACE, 'config')).toBe('config');
    expect(evaluationDatasetName('', DEFAULT_WORKSPACE, 'config')).toBe('config');
  });
});
