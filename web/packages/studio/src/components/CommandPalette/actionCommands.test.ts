// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ACTIONS_GROUP,
  buildActionCommands,
} from '@studio/components/CommandPalette/actionCommands';
import {
  getAgentsListRoute,
  getEvaluationNewRoute,
  getNewCustomizationJobRoute,
  getNewDataDesignerJobRoute,
  getNewFilesetRoute,
  getWorkspaceNewDeploymentRoute,
} from '@studio/routes/utils';

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_MODEL_EVALUATION_FORM_ENABLED', 'true');
});

const WS = 'test-workspace';
const ALL_NAV_IDS = new Set([
  'dataset-list',
  'datasets',
  'agents',
  'custom-models',
  'evaluation-results',
  'deployments',
  'data-designer',
]);

describe('buildActionCommands', () => {
  it('links each action to its create flow when every page is on', () => {
    const commands = buildActionCommands(WS, ALL_NAV_IDS, { onCreateDataset: vi.fn() });

    expect(commands.every((command) => command.group === ACTIONS_GROUP)).toBe(true);
    expect(Object.fromEntries(commands.map((command) => [command.label, command.href]))).toEqual({
      'Create Dataset': undefined,
      'Create Fileset': getNewFilesetRoute(WS),
      'Register Agent': getAgentsListRoute(WS, { register: 'upload' }),
      'Fine-Tune Model': getNewCustomizationJobRoute(WS),
      'Run Model Evaluation': getEvaluationNewRoute(WS),
      'Create Deployment': getWorkspaceNewDeploymentRoute(WS),
      'Generate Synthetic Data': getNewDataDesignerJobRoute(WS),
    });
  });

  it('leaves out actions whose page the side nav hides', () => {
    const commands = buildActionCommands(WS, new Set(['dataset-list', 'jobs']), {
      onCreateDataset: vi.fn(),
    });

    expect(commands.map((command) => command.label)).toEqual(['Create Dataset']);
  });

  it('opens the dataset panel instead of navigating', () => {
    const onCreateDataset = vi.fn();
    const [createDataset] = buildActionCommands(WS, ALL_NAV_IDS, { onCreateDataset });

    createDataset.onSelect?.();

    expect(onCreateDataset).toHaveBeenCalledTimes(1);
  });

  it('offers the shortcut list only when it can be opened', () => {
    const withoutHandler = buildActionCommands(WS, new Set(), { onCreateDataset: vi.fn() });
    const onShowShortcuts = vi.fn();
    const withHandler = buildActionCommands(WS, new Set(), {
      onCreateDataset: vi.fn(),
      onShowShortcuts,
    });

    expect(withoutHandler).toEqual([]);
    expect(withHandler.map((command) => command.label)).toEqual(['Show Keyboard Shortcuts']);
    withHandler[0].onSelect?.();
    expect(onShowShortcuts).toHaveBeenCalledTimes(1);
  });
});
