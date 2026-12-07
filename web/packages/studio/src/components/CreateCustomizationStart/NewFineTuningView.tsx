// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import Nvidia from '@nemo/common/src/svgs/model_icon_nvidia.svg?react';
import { Bookmark } from '@nemo/icons/icons';
import { Banner } from '@nvidia/foundations-react-core';
import { TEMPLATE_GROUP_TITLE } from '@studio/components/CreateCustomizationStart/constants';
import {
  FINE_TUNING_AGENT_PROMPT,
  FINE_TUNING_AI,
  FINE_TUNING_CLI_SNIPPETS,
  FINE_TUNING_ENTITY,
  FINE_TUNING_INTRO,
} from '@studio/components/CreateCustomizationStart/newViewContent';
import { TemplateConflictBanner } from '@studio/components/CreateCustomizationStart/TemplateConflictBanner';
import type { StartSelection } from '@studio/components/CreateCustomizationStart/types';
import { useSavedTemplates } from '@studio/components/CreateCustomizationStart/useSavedTemplates';
import {
  type ConflictResolution,
  useTemplateSetup,
} from '@studio/components/CreateCustomizationStart/useTemplateSetup';
import { type CreateTemplate, NewEntityView } from '@studio/components/Layouts/CreatePageLayout';
import {
  CUSTOMIZATION_TEMPLATES,
  type CustomizationTemplate,
} from '@studio/constants/customizationTemplates';
import { getFilesetRoute } from '@studio/routes/utils';
import { toCustomizationBackend } from '@studio/util/customizationBackend';
import { templateToFormFields } from '@studio/util/forms/customization';
import { type FC, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router';

/** The recipes are NVIDIA's, so they carry its mark. The card sizes every icon the same way. */
const NvidiaTemplateIcon: NonNullable<CreateTemplate['icon']> = ({ size }) => (
  <Nvidia width={size} height={size} className="text-brand" aria-hidden />
);

/** Namespaces saved-template ids so they cannot collide with a curated recipe's id. */
const SAVED_PREFIX = 'saved:';

const savedTemplateKey = (template: { name?: string; id: string }) =>
  `${SAVED_PREFIX}${template.name ?? template.id}`;

interface NewFineTuningViewProps {
  workspace: string;
  /** A template or scratch is chosen and, for a template, its form values are ready. */
  onContinue: (selection: StartSelection) => void;
  /** A goal was typed: the AI drafting step takes it from here. */
  onDescribe: (prompt: string) => void;
}

/**
 * The "New fine-tuning job" tab. Presents the shared create-page layout and keeps the
 * behavior of the older start page: recipes are provisioned before the form can use them,
 * saved templates seed it directly.
 */
export const NewFineTuningView: FC<NewFineTuningViewProps> = ({
  workspace,
  onContinue,
  onDescribe,
}) => {
  const [activeTemplateId, setActiveTemplateId] = useState<string | null>(null);
  const toast = useToast();
  const {
    run: runTemplateSetup,
    statusLabel,
    error: templateError,
    conflict,
    clearConflict,
  } = useTemplateSetup(workspace);
  const isSettingUp = statusLabel !== '';
  const { data: saved } = useSavedTemplates(workspace);

  // Setup outlives a navigation away, and `onContinue` navigates: without this, finishing
  // would pull the user to the form from wherever they had gone. Set on the way in as well
  // as cleared on the way out, so StrictMode's effect replay does not latch it to false.
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // A backend the form has no arm for cannot seed it, so it is not offered.
  const savedTemplates = useMemo(
    () => (saved ?? []).filter((template) => toCustomizationBackend(template.backend)),
    [saved]
  );

  const templates = useMemo<CreateTemplate[]>(
    () => [
      ...savedTemplates.map((template) => ({
        id: savedTemplateKey(template),
        name: template.name ?? template.id,
        description: template.description || 'Saved from an earlier job.',
        group: 'Saved templates',
        icon: Bookmark,
      })),
      ...CUSTOMIZATION_TEMPLATES.map((template) => ({
        id: template.id,
        name: template.title,
        description: template.description,
        group: TEMPLATE_GROUP_TITLE,
        icon: NvidiaTemplateIcon,
      })),
    ],
    [savedTemplates]
  );

  const activeTemplate =
    CUSTOMIZATION_TEMPLATES.find((template) => template.id === activeTemplateId) ?? null;

  const provision = async (template: CustomizationTemplate, resolution?: ConflictResolution) => {
    setActiveTemplateId(template.id);
    const result = await runTemplateSetup(template, resolution);
    // A failed or conflicted run leaves the recipe active, so the banner can resolve it.
    if (!result || !mounted.current) return;

    // Which fileset the job trains on is the point of the recipe, so a reuse is stated.
    if (result.reusedFilesetRef) {
      toast.info(
        <span>
          Reused the existing dataset{' '}
          <Link
            to={getFilesetRoute(workspace, result.reusedFilesetRef)}
            className="text-primary underline"
          >
            {result.reusedFilesetRef}
          </Link>{' '}
          instead of downloading it again.
        </span>,
        { durationMs: 10_000 }
      );
    }

    onContinue({ optionId: 'template', initialValues: result.values });
  };

  const startFromTemplate = (templateId: string) => {
    clearConflict();
    const savedTemplate = savedTemplates.find(
      (template) => savedTemplateKey(template) === templateId
    );
    if (savedTemplate) {
      const initialValues = templateToFormFields(savedTemplate);
      if (initialValues) {
        onContinue({
          optionId: 'template',
          initialValues,
          savedTemplateName: savedTemplate.name ?? savedTemplate.id,
        });
      }
      return;
    }
    const recipe = CUSTOMIZATION_TEMPLATES.find((template) => template.id === templateId);
    if (recipe) void provision(recipe);
  };

  return (
    <NewEntityView
      entity={FINE_TUNING_ENTITY}
      intro={{ ...FINE_TUNING_INTRO, actions: [...FINE_TUNING_INTRO.actions] }}
      ai={{ ...FINE_TUNING_AI, examples: [...FINE_TUNING_AI.examples], onSubmit: onDescribe }}
      terminal={{
        cliSnippets: FINE_TUNING_CLI_SNIPPETS,
        agentPrompt: FINE_TUNING_AGENT_PROMPT,
      }}
      templates={templates}
      onSelectTemplate={startFromTemplate}
      onStartFromScratch={() => onContinue({ optionId: 'scratch' })}
      disabled={isSettingUp}
      pendingTemplate={
        isSettingUp && activeTemplateId ? { id: activeTemplateId, label: statusLabel } : undefined
      }
      slotBanner={
        conflict ? (
          <TemplateConflictBanner
            conflict={conflict}
            busy={isSettingUp}
            onRename={() =>
              activeTemplate && void provision(activeTemplate, { action: 'rename', conflict })
            }
            onReplace={() =>
              activeTemplate && void provision(activeTemplate, { action: 'replace', conflict })
            }
          />
        ) : templateError ? (
          <Banner kind="inline" status="error">
            {templateError}
          </Banner>
        ) : null
      }
    />
  );
};
