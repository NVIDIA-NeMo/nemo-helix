// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CommandItem } from '@studio/components/CommandPalette/types';
import { MODEL_EVALUATION_FORM_ENABLED } from '@studio/constants/environment';
import {
  getAgentsListRoute,
  getEvaluationNewRoute,
  getNewCustomizationJobRoute,
  getNewDataDesignerJobRoute,
  getNewFilesetRoute,
  getWorkspaceNewDeploymentRoute,
} from '@studio/routes/utils';

export const ACTIONS_GROUP = 'Actions';

export interface ActionCommandHandlers {
  /** Opens the New Dataset panel, which has no URL of its own. */
  onCreateDataset: () => void;
  /** Opens the keyboard shortcut list. The action is left out without it. */
  onShowShortcuts?: () => void;
}

interface ActionDefinition {
  readonly id: string;
  readonly label: string;
  readonly keywords: readonly string[];
  /** The side-nav row whose page this action creates into; no row means the feature is off. */
  readonly requiresNavId?: string;
  /** A gate the nav can't express, e.g. a flag on the create form alone. */
  readonly enabled?: boolean;
  readonly target: Pick<CommandItem, 'href' | 'onSelect'>;
}

/**
 * The palette's create actions. Each one is offered only when the side nav shows the page it
 * belongs to, so the feature flags that hide a page hide its action too.
 */
export const buildActionCommands = (
  workspace: string,
  navIds: ReadonlySet<string>,
  handlers: ActionCommandHandlers
): CommandItem[] => {
  const definitions: ActionDefinition[] = [
    {
      id: 'create-dataset',
      label: 'Create Dataset',
      keywords: ['new', 'upload', 'data'],
      requiresNavId: 'dataset-list',
      target: { onSelect: handlers.onCreateDataset },
    },
    {
      id: 'create-fileset',
      label: 'Create Fileset',
      keywords: ['new', 'upload', 'files'],
      // The Filesets row's id is "datasets" for historical reasons.
      requiresNavId: 'datasets',
      target: { href: getNewFilesetRoute(workspace) },
    },
    {
      id: 'register-agent',
      label: 'Register Agent',
      keywords: ['new', 'create', 'upload', 'import'],
      requiresNavId: 'agents',
      target: { href: getAgentsListRoute(workspace, { register: 'upload' }) },
    },
    {
      id: 'fine-tune-model',
      label: 'Fine-Tune Model',
      keywords: ['new', 'customize', 'customization', 'train'],
      requiresNavId: 'custom-models',
      target: { href: getNewCustomizationJobRoute(workspace) },
    },
    {
      id: 'run-model-evaluation',
      label: 'Run Model Evaluation',
      keywords: ['new', 'evaluate', 'eval', 'benchmark'],
      requiresNavId: 'evaluation-results',
      enabled: MODEL_EVALUATION_FORM_ENABLED,
      target: { href: getEvaluationNewRoute(workspace) },
    },
    {
      id: 'create-deployment',
      label: 'Create Deployment',
      keywords: ['new', 'deploy', 'serve', 'nim'],
      requiresNavId: 'deployments',
      target: { href: getWorkspaceNewDeploymentRoute(workspace) },
    },
    {
      id: 'generate-synthetic-data',
      label: 'Generate Synthetic Data',
      keywords: ['new', 'data designer', 'create'],
      requiresNavId: 'data-designer',
      target: { href: getNewDataDesignerJobRoute(workspace) },
    },
    ...(handlers.onShowShortcuts
      ? [
          {
            id: 'show-keyboard-shortcuts',
            label: 'Show Keyboard Shortcuts',
            keywords: ['help', 'keys', 'hotkeys'],
            target: { onSelect: handlers.onShowShortcuts },
          },
        ]
      : []),
  ];

  return definitions
    .filter(
      ({ requiresNavId, enabled = true }) =>
        enabled && (requiresNavId === undefined || navIds.has(requiresNavId))
    )
    .map(({ id, label, keywords, target }) => ({
      id: `action:${id}`,
      label,
      group: ACTIONS_GROUP,
      keywords,
      ...target,
    }));
};
