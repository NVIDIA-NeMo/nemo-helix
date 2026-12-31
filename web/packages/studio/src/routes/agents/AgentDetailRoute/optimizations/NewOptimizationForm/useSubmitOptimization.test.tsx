// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import { EVAL_CONFIG_FILESET_KEY } from '@studio/components/evaluation/experimentEvalConfig';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { entityStoreBaseModel1 } from '@studio/mocks/entity-store/models';
import { server } from '@studio/mocks/node';
import { NewOptimizationForm } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm';
import { DEFAULT_PROMPT_OPTIONS } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/formValues';
import { useSubmitOptimization } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/useSubmitOptimization';
import { intentById } from '@studio/routes/agents/AgentDetailRoute/optimizations/optimizationCatalog';
import type { AgentEvaluationRow } from '@studio/routes/agents/AgentDetailRoute/useAgentDetails';
import { getAgentOptimizationsTabRoute, getAgentOptimizeRoute } from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { parse } from 'yaml';

const AGENT = 'react-agent';
const FILESETS_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets`;
const JOBS_URL = `${PLATFORM_BASE_URL}/apis/agent-optimization/v2/workspaces/:workspace/jobs/run-strategy`;
const EVALUATION: AgentEvaluationRow = {
  id: 'eval-baseline',
  name: 'baseline',
  workspace: DEFAULT_WORKSPACE,
  experiment_ids: ['exp-quality'],
  experiment_group_id: 'exp-quality',
  dataset_name: 'eval-data',
  metadata: { [EVAL_CONFIG_FILESET_KEY]: 'eval-data' },
  experiments: [
    {
      id: 'exp-quality',
      name: 'Quality',
      description: null,
      isFavorite: false,
      showsEvaluationsOverTime: false,
    },
  ],
};

/** One row scored by a registered judge — enough for the study to stage. */
const EVAL_CONFIG = {
  tasks: [
    {
      id: 'row-1',
      intent: 'Classify this email',
      reference: { answer: 'phishing' },
      metrics: [
        {
          metric_type: 'llm-judge',
          outputs: [{ name: 'accuracy', value_json_schema: { type: 'number' } }],
          payload: {
            kind: 'inline',
            metric: {
              type: 'llm-judge',
              model: 'default/original-judge',
              scores: [{ name: 'accuracy', minimum: 0, maximum: 1 }],
              inference: { max_tokens: 1024 },
              prompt_template:
                'Compare {{ item.reference.answer }} against {{ sample.output_text }}.',
            },
          },
        },
      ],
      inputs: { instruction: 'Classify this email' },
    },
  ],
};

const SubmitForm = ({ evaluation = EVALUATION }: { evaluation?: AgentEvaluationRow }) => {
  const onSubmit = useSubmitOptimization({
    workspace: DEFAULT_WORKSPACE,
    agentName: AGENT,
    evals: [evaluation],
  });
  return (
    <NewOptimizationForm
      agentName={AGENT}
      evals={[evaluation]}
      isEvalsPending={false}
      onBack={() => {}}
      onSubmit={onSubmit}
    />
  );
};

describe('optimization form submission', () => {
  it('renders the original rubric into a legacy optimize bundle without requiring a new judge', async () => {
    const uploaded = new Map<string, string>();
    const submitted: unknown[] = [];
    server.use(
      http.get(`${FILESETS_URL}/eval-data/files`, () =>
        HttpResponse.json({ data: [{ path: 'eval-config.json' }] })
      ),
      http.get(`${FILESETS_URL}/eval-data/-/eval-config.json`, () =>
        HttpResponse.text(JSON.stringify(EVAL_CONFIG))
      ),
      http.get(`${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/agents/${AGENT}`, () =>
        HttpResponse.json({
          name: AGENT,
          config: {
            models: {
              default: {
                provider: 'nvidia',
                model: 'agent-model',
                base_url: 'https://integrate.api.nvidia.com/v1',
                api_key_env: 'NVIDIA_API_KEY',
              },
            },
          },
        })
      ),
      http.get(`${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/models`, () =>
        HttpResponse.json({ data: [entityStoreBaseModel1] })
      ),
      http.put(`${FILESETS_URL}/:name/-/*`, async ({ request }) => {
        const path = decodeURIComponent(new URL(request.url).pathname.split('/-/')[1]);
        uploaded.set(path, await request.text());
        return new HttpResponse(null, { status: 200 });
      }),
      http.post(JOBS_URL, async ({ request }) => {
        submitted.push(await request.json());
        return HttpResponse.json({ name: 'study-1' });
      })
    );
    const user = userEvent.setup();
    renderRoute(undefined, {
      history: getAgentOptimizeRoute(DEFAULT_WORKSPACE, AGENT),
      routes: [
        {
          path: `${ROUTES.workspace.agentDetail}/*`,
          element: (
            <>
              <SubmitForm />
              <LocationDisplay />
            </>
          ),
        },
      ],
    });

    await screen.findByText('baseline');
    await user.click(screen.getByRole('radio', { name: /Quick/ }));
    await user.click(screen.getByRole('button', { name: 'Run optimization' }));

    await waitFor(() =>
      expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID).textContent).toBe(
        getAgentOptimizationsTabRoute(DEFAULT_WORKSPACE, AGENT)
      )
    );
    expect(submitted).toHaveLength(1);
    expect(submitted[0]).toMatchObject({
      spec: {
        agent: AGENT,
        strategy: 'config-tuning',
        optimize_config: 'optimize.yaml',
        optimize_config_fileset: expect.stringMatching(
          new RegExp(`^${DEFAULT_WORKSPACE}/${AGENT}-optimize-`)
        ),
      },
    });
    const config = parse(uploaded.get('optimize.yaml')!);
    const baseUrl = `\${NHX_BASE_URL}/apis/inference-gateway/v2/workspaces/${DEFAULT_WORKSPACE}/openai/-/v1`;
    expect(config.models.default).toMatchObject({
      model: 'agent-model',
      base_url: baseUrl,
      api_key_env: 'NEMO_AGENTS_IGW_API_KEY',
    });
    expect(config.models.judge.model).toBe('default/original-judge');
    expect(config.eval.original_evaluation).toBeUndefined();
    expect(config.eval.evaluators.accuracy).toMatchObject({
      _type: 'tunable_rag_evaluator',
      default_scoring: false,
      inference: { max_tokens: 1024 },
    });
    expect(config.optimizer.eval_metrics.average_score.direction).toBe('maximize');
    expect(config.optimizer.search_space.gateway_credential).toEqual({
      type: 'fabric',
      path: 'environment.env.NEMO_AGENTS_IGW_API_KEY',
      values: ['not-used'],
    });
    expect(config.optimizer.numeric.n_trials).toBe(4);
    expect(config.optimizer.experiment_id).toBe('exp-quality');
    expect(JSON.parse(uploaded.get('dataset.json')!)[0]).toMatchObject({
      id: 'row-1',
      question: 'Classify this email',
      answer: expect.stringContaining(
        'Compare phishing against __OPTIMIZATION_CANDIDATE_OUTPUT__.'
      ),
    });
  });

  it('refuses to rewrite a prompt the agent does not have', async () => {
    const submitted: unknown[] = [];
    server.use(
      http.get(`${FILESETS_URL}/eval-data/files`, () =>
        HttpResponse.json({ data: [{ path: 'eval-config.json' }] })
      ),
      http.get(`${FILESETS_URL}/eval-data/-/eval-config.json`, () =>
        HttpResponse.text(JSON.stringify(EVAL_CONFIG))
      ),
      http.get(`${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/agents/${AGENT}`, () =>
        HttpResponse.json({ name: AGENT, config: { models: {} } })
      ),
      http.post(JOBS_URL, async ({ request }) => {
        submitted.push(await request.json());
        return HttpResponse.json({ name: 'study-1' });
      })
    );
    let submit: ReturnType<typeof useSubmitOptimization> | undefined;
    const Capture = () => {
      submit = useSubmitOptimization({
        workspace: DEFAULT_WORKSPACE,
        agentName: AGENT,
        evals: [EVALUATION],
      });
      return null;
    };
    renderRoute(undefined, {
      history: getAgentOptimizeRoute(DEFAULT_WORKSPACE, AGENT),
      routes: [{ path: `${ROUTES.workspace.agentDetail}/*`, element: <Capture /> }],
    });
    await waitFor(() => expect(submit).toBeDefined());

    await expect(
      submit!({
        name: 'study',
        intent: 'accuracy',
        budget: 'quick',
        experimentId: 'exp-quality',
        searchSpace: intentById('accuracy').parameters,
        prompt: {
          ...DEFAULT_PROMPT_OPTIONS,
          enabled: true,
          purpose: 'Answer accurately.',
          model: 'default/rewriter',
        },
      })
    ).rejects.toThrow(/has no system prompt at instructions\.system\.content/);
    expect(submitted).toEqual([]);
  });

  it('says why the evaluation cannot be staged before the user runs the study', async () => {
    renderRoute(undefined, {
      history: getAgentOptimizeRoute(DEFAULT_WORKSPACE, AGENT),
      routes: [
        {
          path: `${ROUTES.workspace.agentDetail}/*`,
          element: <SubmitForm evaluation={{ ...EVALUATION, metadata: {} }} />,
        },
      ],
    });

    expect(await screen.findByText(/has no stored eval config/)).toBeInTheDocument();
  });
});
