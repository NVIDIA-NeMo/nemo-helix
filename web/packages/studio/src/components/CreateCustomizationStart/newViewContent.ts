// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { TerminalSnippet } from '@studio/components/Layouts/CreatePageLayout';
import {
  LINK_DOCS_CONCEPTS_CUSTOMIZATION,
  LINK_DOCS_FINE_TUNE_TUTORIALS,
} from '@studio/constants/links';

export const FINE_TUNING_ENTITY = 'fine-tuning job';

export const FINE_TUNING_INTRO = {
  title: 'Fine-tune a model',
  description: 'Customize an available model with fine-tuning to meet your specific needs',
  actions: [
    { label: 'Tutorials', href: LINK_DOCS_FINE_TUNE_TUTORIALS, primary: true },
    { label: 'Read the Docs', href: LINK_DOCS_CONCEPTS_CUSTOMIZATION },
  ],
} as const;

export const FINE_TUNING_AI = {
  description: 'Tell us the model behavior you want and we will draft the job for you.',
  placeholder:
    'e.g. Fine-tune a small model to answer questions about our product docs, cheap to serve on one GPU.',
  examples: ['Customer support chatbot', 'Summarize legal documents'],
} as const;

/** Real syntax from the nemo-customizer skill (fast-path-sft.md). */
export const FINE_TUNING_CLI_SNIPPETS: readonly TerminalSnippet[] = [
  {
    label: '1. Upload your dataset',
    code: [
      'nemo files filesets create my-dataset \\',
      '  --workspace default --purpose dataset',
      'nemo files upload ./train.jsonl my-dataset \\',
      '  --workspace default --remote-path train.jsonl',
    ].join('\n'),
  },
  { label: '2. See every job field', code: 'nemo customization automodel explain' },
  {
    label: '3. Check, then submit your job.json',
    code: [
      'nemo customization automodel --job-json job.json \\',
      '  --workspace default --dry-run',
      'nemo customization automodel --job-json job.json \\',
      '  --workspace default',
    ].join('\n'),
  },
];

export const FINE_TUNING_AGENT_PROMPT = [
  'Fine-tune a model for me with NeMo Helix.',
  'Read plugins/nemo-customizer/src/nemo_customizer/skills/nemo-customizer/SKILL.md and follow it step by step.',
  'Ask me which base model and dataset to use, confirm the plan with me, then run a dry run before you submit.',
].join('\n\n');
