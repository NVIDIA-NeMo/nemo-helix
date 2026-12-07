// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { TerminalSnippet } from '@studio/components/Layouts/CreatePageLayout';
import {
  LINK_DOCS_DATA_DESIGNER,
  LINK_DOCS_DATA_DESIGNER_TUTORIALS,
} from '@studio/constants/links';

export const DATA_DESIGNER_ENTITY = 'data generation job';

export const DATA_DESIGNER_INTRO = {
  title: 'Generate synthetic data',
  description:
    'Design a dataset column by column, preview samples, then generate it at scale — no JSON to write',
  actions: [
    { label: 'Tutorials', href: LINK_DOCS_DATA_DESIGNER_TUTORIALS, primary: true },
    { label: 'Read the Docs', href: LINK_DOCS_DATA_DESIGNER },
  ],
} as const;

export const DATA_DESIGNER_AI_DESCRIPTION =
  'Describe the rows you want and we will lay out the columns for you.';
export const DATA_DESIGNER_AI_PLACEHOLDER =
  'e.g. 200 customer support emails for training a phishing triage agent, each labelled as phishing or legitimate.';

/** Real syntax from the data-designer skill (workflows/autopilot.md, references/platform-execution.md). */
export const DATA_DESIGNER_CLI_SNIPPETS: readonly TerminalSnippet[] = [
  { label: '1. Learn the config format', code: 'nemo data-designer agent context' },
  {
    label: '2. Check your config',
    code: [
      'nemo data-designer validate config.py',
      'nemo data-designer check-models config.py',
    ].join('\n'),
  },
  { label: '3. Preview sample rows', code: 'nemo data-designer preview config.py --save-results' },
  {
    label: '4. Generate the dataset',
    code: 'nemo data-designer create config.py --num-records 1000',
  },
];

export const DATA_DESIGNER_AGENT_PROMPT = [
  'Generate a synthetic dataset for me with NeMo Helix Data Designer.',
  'Read plugins/nemo-data-designer/src/nemo_data_designer_plugin/skills/data-designer/SKILL.md and follow it step by step.',
  'Ask me what the dataset is for and what each column should hold, validate the config, and show me a preview before you generate the full dataset.',
].join('\n\n');
