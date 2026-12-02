// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CodingAgentPromptEditor } from '@studio/components/CodingAgentPromptEditor';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { traceImportPrompt } from '@studio/routes/agents/AgentDetailRoute/overview/codingAgentPrompts';
import type { FC } from 'react';

interface TraceImportSkillPromptProps {
  workspace: string;
  agent?: string;
  className?: string;
  title?: string;
  collapsible?: boolean;
}

export const TraceImportSkillPrompt: FC<TraceImportSkillPromptProps> = ({
  workspace,
  agent,
  className,
  title,
  collapsible,
}) => (
  <CodingAgentPromptEditor
    prompt={traceImportPrompt({ workspace, agent, baseUrl: PLATFORM_BASE_URL })}
    className={className}
    title={title}
    collapsible={collapsible}
  />
);
