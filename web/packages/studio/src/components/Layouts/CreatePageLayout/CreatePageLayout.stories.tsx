// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Bookmark, Cube, Code } from '@nemo/icons/icons';
import { Text } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import {
  CreatePageLayout,
  type CreatePageTab,
  type CreateTemplate,
  NewEntityView,
  type TerminalSnippet,
} from '@studio/components/Layouts/CreatePageLayout';
import { useState } from 'react';

const ENTITY = 'fine-tuning job';

/** Real syntax from the nemo-customizer skill (fast-path-sft.md). */
const CLI_SNIPPETS: readonly TerminalSnippet[] = [
  {
    label: '1. Upload your dataset',
    code: [
      'nemo files filesets create my-dataset \\',
      '  --workspace default --purpose dataset',
      'nemo files upload ./train.jsonl my-dataset \\',
      '  --workspace default --remote-path train.jsonl',
    ].join('\n'),
  },
  {
    label: '2. See every job field',
    code: 'nemo customization automodel explain',
  },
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

const AGENT_PROMPT = [
  'Fine-tune a model for me with NeMo Helix.',
  'Read plugins/nemo-customizer/src/nemo_customizer/skills/nemo-customizer/SKILL.md and follow it step by step.',
  'Ask me which base model and dataset to use, confirm the plan with me, then run a dry run before you submit.',
].join('\n\n');

/** Placeholder templates, to be replaced with real ones. */
const TEMPLATES: readonly CreateTemplate[] = [
  {
    id: 'support-lora',
    icon: Cube,
    name: 'Customer support assistant',
    description: 'LoRA fine-tune on support conversations.',
  },
  {
    id: 'domain-sft',
    icon: Cube,
    name: 'Domain knowledge',
    description: 'Full SFT on your own question-and-answer pairs.',
  },
  {
    id: 'tool-use',
    icon: Code,
    name: 'Tool calling',
    description: 'Teach a model your function schemas.',
  },
];

const TEMPLATE_GROUPS = ['Saved templates', 'NVIDIA recipes', 'Community'] as const;

/** Grouped like Data Designer's picker: a few saved ones, then curated sets under their own headings. */
const MANY_TEMPLATES: readonly CreateTemplate[] = Array.from({ length: 12 }, (_, index) => ({
  id: `template-${index}`,
  name: `Template ${index + 1}`,
  description: 'A one-line description of what this template sets up.',
  group: TEMPLATE_GROUPS[Math.min(Math.floor(index / 4), TEMPLATE_GROUPS.length - 1)],
  icon: [Bookmark, Cube, Code][Math.min(Math.floor(index / 4), 2)],
}));

type Tab = 'new' | 'jobs' | 'datasets';

interface StoryArgs {
  templates: readonly CreateTemplate[];
  extraTab: boolean;
  initialTab: Tab;
}

const CreatePageLayoutStory = ({ templates, extraTab, initialTab }: StoryArgs) => {
  const [selectedTab, setSelectedTab] = useState<Tab>(initialTab);

  const tabs: CreatePageTab<Tab>[] = [
    {
      value: 'new',
      label: 'New fine-tuning job',
      content: (
        <NewEntityView
          entity={ENTITY}
          intro={{
            title: 'Fine-tune a model',
            description:
              'Customize an available model with fine-tuning to meet your specific needs',
            actions: [
              { label: 'Tutorials', href: '#tutorials', primary: true },
              { label: 'Read the Docs', href: '#docs' },
            ],
          }}
          ai={{
            description: 'Tell us the model behavior you want and we will draft the job for you.',
            placeholder:
              'e.g. Fine-tune a small model to answer questions about our product docs, cheap to serve on one GPU.',
            examples: ['Customer support chatbot', 'Summarize legal documents'],
            onSubmit: () => undefined,
          }}
          terminal={{ cliSnippets: CLI_SNIPPETS, agentPrompt: AGENT_PROMPT }}
          templates={templates}
          onSelectTemplate={() => undefined}
          onStartFromScratch={() => undefined}
        />
      ),
    },
    {
      value: 'jobs',
      label: 'Fine-tuning jobs',
      content: <Text>The jobs table sits here.</Text>,
    },
    ...(extraTab
      ? [
          {
            value: 'datasets' as const,
            label: 'Datasets',
            content: <Text>Datasets sit here.</Text>,
          },
        ]
      : []),
  ];

  return (
    // The preview wraps every story in 1rem of padding, so subtract it to fill the page exactly.
    <div className="h-[calc(100vh-2rem)]">
      <CreatePageLayout
        title="Model fine-tuning"
        slotDescription="Customize open models on your own data."
        tabs={tabs}
        selectedTab={selectedTab}
        onTabChange={setSelectedTab}
      />
    </div>
  );
};

const meta = {
  component: CreatePageLayoutStory,
  title: 'Studio/Layouts/CreatePageLayout',
  parameters: { layout: 'fullscreen' },
  args: { templates: TEMPLATES, extraTab: false, initialTab: 'new' },
} satisfies Meta<typeof CreatePageLayoutStory>;

export default meta;
type Story = StoryObj<typeof meta>;

/** Finetuning: the first route to use the pattern. */
export const Finetuning: Story = {};

/** The list tab, selected. */
export const ListTab: Story = { args: { initialTab: 'jobs' } };

/** Long, grouped template lists: each group gets a heading, and the whole page scrolls. */
export const ManyTemplates: Story = { args: { templates: MANY_TEMPLATES } };

/** The tab list is data-driven: a route can declare more than two. */
export const ThreeTabs: Story = { args: { extraTab: true } };
