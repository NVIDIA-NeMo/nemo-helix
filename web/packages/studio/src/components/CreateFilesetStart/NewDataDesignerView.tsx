// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { PROMPT_SUGGESTIONS } from '@studio/components/CreateFilesetStart/constants';
import {
  DATA_DESIGNER_AGENT_PROMPT,
  DATA_DESIGNER_AI_DESCRIPTION,
  DATA_DESIGNER_AI_PLACEHOLDER,
  DATA_DESIGNER_CLI_SNIPPETS,
  DATA_DESIGNER_ENTITY,
  DATA_DESIGNER_INTRO,
} from '@studio/components/CreateFilesetStart/newViewContent';
import { buildTemplateGroups } from '@studio/components/CreateFilesetStart/templateGroups';
import type { StartSelection } from '@studio/components/CreateFilesetStart/types';
import { type CreateTemplate, NewEntityView } from '@studio/components/Layouts/CreatePageLayout';
import { type FC, useMemo } from 'react';

interface NewDataDesignerViewProps {
  /** A template or scratch is chosen: the build canvas takes it from here. */
  onContinue: (selection: StartSelection) => void;
  /** A description was typed: the AI drafting step takes it from here. */
  onDescribe: (prompt: string) => void;
}

const EXAMPLES = PROMPT_SUGGESTIONS.map(({ label, prompt }) => ({ label, prompt }));

/** The "New Data Designer job" tab: the shared create-page layout over Data Designer's recipes. */
export const NewDataDesignerView: FC<NewDataDesignerViewProps> = ({ onContinue, onDescribe }) => {
  const templates = useMemo<CreateTemplate[]>(
    () =>
      buildTemplateGroups().flatMap((group) =>
        group.templates.map((template) => ({
          id: template.id,
          name: template.name,
          description: template.description,
          group: group.title,
          icon: template.icon,
          iconColor: group.accent,
        }))
      ),
    []
  );

  return (
    <NewEntityView
      entity={DATA_DESIGNER_ENTITY}
      intro={{ ...DATA_DESIGNER_INTRO, actions: [...DATA_DESIGNER_INTRO.actions] }}
      ai={{
        description: DATA_DESIGNER_AI_DESCRIPTION,
        placeholder: DATA_DESIGNER_AI_PLACEHOLDER,
        examples: EXAMPLES,
        onSubmit: onDescribe,
      }}
      terminal={{
        cliSnippets: DATA_DESIGNER_CLI_SNIPPETS,
        agentPrompt: DATA_DESIGNER_AGENT_PROMPT,
      }}
      templates={templates}
      onSelectTemplate={(templateId) => onContinue({ optionId: 'template', templateId })}
      onStartFromScratch={() => onContinue({ optionId: 'scratch' })}
    />
  );
};
