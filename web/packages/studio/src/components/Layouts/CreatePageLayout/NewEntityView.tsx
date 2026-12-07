// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Stack } from '@nvidia/foundations-react-core';
import { DescribeWithAiHero } from '@studio/components/Layouts/CreatePageLayout/DescribeWithAiHero';
import { Intro } from '@studio/components/Layouts/CreatePageLayout/Intro';
import { OrDivider } from '@studio/components/Layouts/CreatePageLayout/OrDivider';
import { ScratchSection } from '@studio/components/Layouts/CreatePageLayout/ScratchSection';
import { TemplateList } from '@studio/components/Layouts/CreatePageLayout/TemplateList';
import { TerminalCreateSection } from '@studio/components/Layouts/CreatePageLayout/TerminalCreateSection';
import type { NewEntityViewProps } from '@studio/components/Layouts/CreatePageLayout/types';
import type { FC } from 'react';

/**
 * The "New <entity>" tab. Left, at 3:2, the ways to create it yourself (describe it, use the
 * terminal, build from scratch); right, templates to start from. The columns stack below `lg`.
 */
export const NewEntityView: FC<NewEntityViewProps> = ({
  entity,
  intro,
  ai,
  terminal,
  templates,
  onSelectTemplate,
  onStartFromScratch,
  slotBanner,
  disabled,
  pendingTemplate,
}) => (
  <Stack gap="density-xl" className="mx-auto w-full max-w-[1152px]">
    {slotBanner}
    <div className="grid w-full grid-cols-1 gap-6 lg:grid-cols-[3fr_auto_2fr] lg:gap-8">
      <Stack gap="density-2xl" className="min-w-0">
        {intro ? <Intro {...intro} /> : null}
        <DescribeWithAiHero {...ai} disabled={disabled} />
        <TerminalCreateSection
          entity={entity}
          cliSnippets={terminal.cliSnippets}
          agentPrompt={terminal.agentPrompt}
        />
        <ScratchSection
          entity={entity}
          onStartFromScratch={onStartFromScratch}
          disabled={disabled}
        />
      </Stack>

      <OrDivider />

      <TemplateList
        templates={templates}
        onSelectTemplate={onSelectTemplate}
        disabled={disabled}
        pendingTemplate={pendingTemplate}
      />
    </div>
  </Stack>
);
