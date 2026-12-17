// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ModelPanelTab } from '@studio/components/sidePanels/ModelPanels/ModelPanel/constants';
import { FilesetDetailTab } from '@studio/routes/FilesetDetailRoute/constants';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import {
  getEvaluationBenchmarkDetailsRoute,
  getEvaluationBenchmarkListRoute,
  getEvaluationMetricDetailsRoute,
  getEvaluationMetricRunRoute,
  getEvaluationMetricsRunRoute,
  getEvaluationNewRoute,
  getEvaluationSessionDetailRoute,
  getDatasetDetailRoute,
  getFilesetDetailRoute,
  getFilesetRoute,
  getIntakeSessionRoute,
  getIntakeSessionTraceRoute,
  getWorkspaceBaseModelsRoute,
  getWorkspaceCustomizationJobListRoute,
  getWorkspaceInferenceProvidersRoute,
  getBaseModelDetailRoute,
  getModelCompareRoute,
  getModelDetailRoute,
  getNewFilesetRoute,
} from '@studio/routes/utils';

describe('Evaluation route helpers', () => {
  const workspace = 'test-workspace';

  describe('getEvaluationMetricDetailsRoute', () => {
    it('should generate correct evaluation metric details URL', () => {
      const jobId = 'job-123';

      const result = getEvaluationMetricDetailsRoute(workspace, jobId);

      expect(result).toBe('/workspaces/test-workspace/evaluation/metrics/job-123');
    });
  });

  describe('getEvaluationMetricsRunRoute', () => {
    it('appends an encoded model query param when a model is provided', () => {
      expect(getEvaluationMetricsRunRoute(workspace, { model: 'test-namespace/model-a' })).toBe(
        '/workspaces/test-workspace/evaluation/metrics/run?model=test-namespace%2Fmodel-a'
      );
    });
  });

  describe('getEvaluationMetricRunRoute', () => {
    it('appends an encoded model query param when a metric and model are provided', () => {
      expect(
        getEvaluationMetricRunRoute(workspace, 'toxicity', {
          model: 'test-namespace/model-a',
        })
      ).toBe(
        '/workspaces/test-workspace/evaluation/metrics/toxicity/run?model=test-namespace%2Fmodel-a'
      );
    });
  });

  describe('getEvaluationNewRoute', () => {
    it('opens the wizard with no model chosen by default', () => {
      expect(getEvaluationNewRoute(workspace)).toBe('/workspaces/test-workspace/evaluation/new');
    });

    it('pre-selects an encoded model when one is given', () => {
      expect(getEvaluationNewRoute(workspace, { model: 'test-namespace/model-a' })).toBe(
        '/workspaces/test-workspace/evaluation/new?model=test-namespace%2Fmodel-a'
      );
    });
  });

  describe('getEvaluationBenchmarkListRoute', () => {
    it('should generate the benchmarks list URL', () => {
      expect(getEvaluationBenchmarkListRoute(workspace)).toBe(
        '/workspaces/test-workspace/evaluation/benchmarks'
      );
    });
  });

  describe('getEvaluationBenchmarkDetailsRoute', () => {
    it('should generate a benchmark details URL', () => {
      expect(getEvaluationBenchmarkDetailsRoute(workspace, 'my-benchmark')).toBe(
        '/workspaces/test-workspace/evaluation/benchmarks/my-benchmark'
      );
    });
  });
});

describe('getFilesetRoute', () => {
  const workspace = 'test-workspace';

  it('routes a bare name to the detail page', () => {
    expect(getFilesetRoute(workspace, 'unchanged-blue')).toBe(
      '/workspaces/test-workspace/filesets/unchanged-blue'
    );
  });

  it('drops the namespace from a full entity reference', () => {
    expect(getFilesetRoute(workspace, 'default/unchanged-blue')).toBe(
      '/workspaces/test-workspace/filesets/unchanged-blue'
    );
  });
});

describe('getWorkspaceInferenceProvidersRoute', () => {
  const workspace = 'test-workspace';

  it('returns base inference providers path when no options are given', () => {
    expect(getWorkspaceInferenceProvidersRoute(workspace)).toBe(
      '/workspaces/test-workspace/inference-providers'
    );
  });

  it('appends create=true and preset query params when a preset is provided', () => {
    expect(getWorkspaceInferenceProvidersRoute(workspace, { preset: 'build' })).toBe(
      '/workspaces/test-workspace/inference-providers?create=true&preset=build'
    );
  });
});

describe('getWorkspaceBaseModelsRoute (deep linking)', () => {
  const workspace = 'my-workspace';

  it('returns base models list path when no options', () => {
    expect(getWorkspaceBaseModelsRoute(workspace)).toBe('/workspaces/my-workspace/base-models');
  });

  it('encodes model names with special characters (e.g. slash) for the path', () => {
    expect(getWorkspaceBaseModelsRoute(workspace, { model: 'org/my-model' })).toBe(
      '/workspaces/my-workspace/base-models/org%2Fmy-model/details'
    );
  });

  it('defaults to the details path segment when a model is provided without a tab', () => {
    expect(getWorkspaceBaseModelsRoute(workspace, { model: 'my-model' })).toBe(
      '/workspaces/my-workspace/base-models/my-model/details'
    );
  });

  it('appends the tab path segment when both model and tab are provided', () => {
    expect(
      getWorkspaceBaseModelsRoute(workspace, {
        model: 'my-model',
        tab: ModelPanelTab.Chat,
      })
    ).toBe('/workspaces/my-workspace/base-models/my-model/chat');
  });

  it('keeps the details path segment when the details tab is provided', () => {
    expect(
      getWorkspaceBaseModelsRoute(workspace, {
        model: 'my-model',
        tab: ModelPanelTab.Details,
      })
    ).toBe('/workspaces/my-workspace/base-models/my-model/details');
  });

  it('preserves provided query params on model detail paths', () => {
    const searchParams = new URLSearchParams({
      s: 'llama',
      tab: 'fine-tunable',
      sort: '-created_at',
    });

    expect(getWorkspaceBaseModelsRoute(workspace, { model: 'my-model', searchParams })).toBe(
      `/workspaces/my-workspace/base-models/my-model/details?${searchParams.toString()}`
    );
  });

  it('combines provided query params with the tab path segment', () => {
    const searchParams = new URLSearchParams({ s: 'llama' });

    expect(
      getWorkspaceBaseModelsRoute(workspace, {
        model: 'my-model',
        tab: ModelPanelTab.Chat,
        searchParams,
      })
    ).toBe('/workspaces/my-workspace/base-models/my-model/chat?s=llama');
  });

  it('preserves provided query params on base models list paths', () => {
    const searchParams = new URLSearchParams({ s: 'llama', sort: '-created_at' });

    expect(getWorkspaceBaseModelsRoute(workspace, { searchParams })).toBe(
      '/workspaces/my-workspace/base-models?s=llama&sort=-created_at'
    );
  });
});

describe('getWorkspaceCustomizationJobListRoute (panel deep linking)', () => {
  const workspace = 'my-workspace';

  it('returns the fine-tuning list path when no model is provided', () => {
    expect(getWorkspaceCustomizationJobListRoute(workspace)).toBe(
      '/workspaces/my-workspace/fine-tune/models'
    );
  });

  it('defaults to the details path segment when a model is provided without a tab', () => {
    expect(getWorkspaceCustomizationJobListRoute(workspace, { model: 'my-model' })).toBe(
      '/workspaces/my-workspace/fine-tune/models/my-model/details'
    );
  });

  it('nests the adapter under its model and appends the tab segment', () => {
    expect(
      getWorkspaceCustomizationJobListRoute(workspace, {
        model: 'my-model',
        adapter: 'my-adapter',
        tab: ModelPanelTab.Chat,
      })
    ).toBe('/workspaces/my-workspace/fine-tune/models/my-model/adapters/my-adapter/chat');
  });

  it('ignores an adapter without a model', () => {
    expect(getWorkspaceCustomizationJobListRoute(workspace, { adapter: 'my-adapter' })).toBe(
      '/workspaces/my-workspace/fine-tune/models'
    );
  });

  it('preserves provided query params on list and panel paths', () => {
    const searchParams = new URLSearchParams({ s: 'qwen', sort: '-created_at' });

    expect(getWorkspaceCustomizationJobListRoute(workspace, { searchParams })).toBe(
      '/workspaces/my-workspace/fine-tune/models?s=qwen&sort=-created_at'
    );
    expect(
      getWorkspaceCustomizationJobListRoute(workspace, { model: 'my-model', searchParams })
    ).toBe('/workspaces/my-workspace/fine-tune/models/my-model/details?s=qwen&sort=-created_at');
  });
});

describe('intake session detail routes', () => {
  it('builds session, trace, and span links', () => {
    expect(getIntakeSessionRoute('my-workspace', 'session-1')).toBe(
      '/workspaces/my-workspace/intake/sessions/session-1'
    );
    expect(getIntakeSessionTraceRoute('my-workspace', 'session-1', 'trace-1')).toBe(
      '/workspaces/my-workspace/intake/sessions/session-1?traceId=trace-1'
    );
    expect(
      getIntakeSessionTraceRoute('my-workspace', 'session-1', 'trace-1', { spanId: 'span-1' })
    ).toBe('/workspaces/my-workspace/intake/sessions/session-1?traceId=trace-1&spanId=span-1');
  });

  it('encodes session IDs in Intake and Evaluation paths', () => {
    expect(getIntakeSessionRoute('my-workspace', 'session / 1')).toBe(
      '/workspaces/my-workspace/intake/sessions/session%20%2F%201'
    );
    expect(
      getEvaluationSessionDetailRoute(
        'my-workspace',
        'experiment-group',
        'evaluation',
        'session / 1'
      )
    ).toBe(
      '/workspaces/my-workspace/experiment/experiment-group/evaluation/sessions/session%20%2F%201'
    );
  });
});

describe('getNewFilesetRoute', () => {
  it('uses a segment no fileset name can take, so a fileset named "new" stays reachable', () => {
    expect(getNewFilesetRoute('my-workspace')).toBe('/workspaces/my-workspace/filesets/~new');
    expect(getFilesetDetailRoute('my-workspace', 'new')).toBe(
      '/workspaces/my-workspace/filesets/new'
    );
  });
});

describe('getFilesetDetailRoute', () => {
  // Callers must pass raw values: the helper encodes the path param via generatePath and
  // query params via URLSearchParams. Pre-encoding would double-encode.
  it.each([
    ['my-fileset', 'my-fileset'],
    ['100% coverage', '100%25%20coverage'],
    ['tag#1', 'tag%231'],
  ])('encodes %j exactly once', (filesetName, encoded) => {
    expect(getFilesetDetailRoute('my-workspace', filesetName)).toBe(
      `/workspaces/my-workspace/filesets/${encoded}`
    );
  });

  it('opens the Files tab when a folder or file is given', () => {
    expect(getFilesetDetailRoute('my-workspace', 'set', { folder: 'nested/folder 1' })).toBe(
      '/workspaces/my-workspace/filesets/set/files?filesetFolder=nested%2Ffolder+1'
    );
    expect(getFilesetDetailRoute('my-workspace', 'set', { file: 'a/b.jsonl' })).toBe(
      '/workspaces/my-workspace/filesets/set/files?file=a%2Fb.jsonl'
    );
  });

  it('respects an explicit tab', () => {
    expect(getFilesetDetailRoute('my-workspace', 'set', { tab: FilesetDetailTab.Card })).toBe(
      '/workspaces/my-workspace/filesets/set/card'
    );
  });
});

describe('getDatasetDetailRoute', () => {
  it('builds the detail page under /datasets with the same query options', () => {
    expect(getDatasetDetailRoute('my-workspace', '100% coverage')).toBe(
      '/workspaces/my-workspace/datasets/100%25%20coverage'
    );
    expect(getDatasetDetailRoute('my-workspace', 'set', { folder: 'nested' })).toBe(
      '/workspaces/my-workspace/datasets/set/files?filesetFolder=nested'
    );
  });
});

describe('getModelCompareRoute', () => {
  it('opens the Playground, preselecting a model when given', () => {
    expect(getModelCompareRoute('ws')).toBe('/workspaces/ws/playground');
    expect(getModelCompareRoute('ws', { model: 'ws/my-model' })).toBe(
      '/workspaces/ws/playground?model=ws%2Fmy-model'
    );
  });
});

describe('getModelDetailRoute', () => {
  it('builds model and adapter paths under fine-tune', () => {
    expect(getModelDetailRoute('ws', 'my-model')).toBe('/workspaces/ws/fine-tune/models/my-model');
    expect(getModelDetailRoute('ws', 'my-model', { adapterName: 'my-adapter' })).toBe(
      '/workspaces/ws/fine-tune/models/my-model/adapters/my-adapter'
    );
  });

  it('adds the tab as a path segment, except for the default Details tab', () => {
    expect(getModelDetailRoute('ws', 'my-model', { tab: ModelDetailTab.Training })).toBe(
      '/workspaces/ws/fine-tune/models/my-model/training'
    );
    expect(
      getModelDetailRoute('ws', 'my-model', {
        adapterName: 'my-adapter',
        tab: ModelDetailTab.Evaluations,
      })
    ).toBe('/workspaces/ws/fine-tune/models/my-model/adapters/my-adapter/evaluations');
    expect(getModelDetailRoute('ws', 'my-model', { tab: ModelDetailTab.Details })).toBe(
      '/workspaces/ws/fine-tune/models/my-model'
    );
  });
});

describe('getBaseModelDetailRoute', () => {
  it('puts the tab in the catalog URL', () => {
    expect(getBaseModelDetailRoute('ws', 'my-model', ModelDetailTab.Deployment)).toBe(
      '/workspaces/ws/base-models/my-model/deployment'
    );
    expect(getBaseModelDetailRoute('ws', 'my-model')).toBe('/workspaces/ws/base-models/my-model');
  });
});
