// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Stack, Text } from '@nvidia/foundations-react-core';
import { LevelHeading } from '@studio/components/Layouts/CreatePageLayout/LevelHeading';
import { StartCard } from '@studio/components/Layouts/CreatePageLayout/StartCard';
import type {
  CreateTemplate,
  TemplateListProps,
} from '@studio/components/Layouts/CreatePageLayout/types';
import { INTERMEDIATE } from '@studio/components/StartOptions/levels';
import type { FC } from 'react';

interface TemplateSection {
  readonly title: string | undefined;
  readonly templates: CreateTemplate[];
}

/** Groups templates by their `group`, keeping the order each group first appears in. */
const toSections = (templates: readonly CreateTemplate[]): TemplateSection[] => {
  const sections: TemplateSection[] = [];
  for (const template of templates) {
    const section = sections.find((candidate) => candidate.title === template.group);
    if (section) section.templates.push(template);
    else sections.push({ title: template.group, templates: [template] });
  }
  return sections;
};

/**
 * "Start with a template": a heading and a flat list of cards, with no panel around them. When
 * templates declare a `group`, each group gets a small heading, as in `StartOptions/TemplateGroups`.
 */
export const TemplateList: FC<TemplateListProps> = ({
  templates,
  onSelectTemplate,
  disabled,
  pendingTemplate,
}) => (
  <Stack gap="density-lg">
    <Text kind="title/xs" className="shrink-0 font-bold">
      <LevelHeading title="Start with a template" level={INTERMEDIATE} />
    </Text>
    <Stack gap="density-2xl">
      {toSections(templates).map((section) => (
        <Stack key={section.title ?? ''} gap="density-md">
          {section.title ? <Text kind="label/bold/md">{section.title}</Text> : null}
          {section.templates.map((template) => (
            <StartCard
              key={template.id}
              name={template.name}
              description={template.description}
              icon={template.icon}
              iconColor={template.iconColor}
              disabled={disabled}
              pendingLabel={pendingTemplate?.id === template.id ? pendingTemplate.label : undefined}
              onClick={() => onSelectTemplate(template.id)}
            />
          ))}
        </Stack>
      ))}
    </Stack>
  </Stack>
);
