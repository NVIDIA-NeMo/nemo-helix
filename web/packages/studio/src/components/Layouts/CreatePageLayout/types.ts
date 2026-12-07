// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { StartTemplate } from '@studio/components/StartOptions/types';
import type { ReactNode } from 'react';

/** One tab of a create page. Tab 0 is the "New <entity>" view; the route declares the rest. */
export interface CreatePageTab<T extends string = string> {
  readonly value: T;
  readonly label: string;
  readonly content: ReactNode;
  readonly disabled?: boolean;
}

/** A starting point the user can pick from the "Start with a template" column. */
export interface CreateTemplate {
  readonly id: string;
  readonly name: string;
  readonly description: string;
  /** Section heading to list it under. Templates sharing a group sit together; omit for none. */
  readonly group?: string;
  /** Icon from `@nemo/icons/icons`, as the main app's templates use. */
  readonly icon?: StartTemplate['icon'];
  /** Colour for the icon, e.g. a section's accent token. Defaults to the text colour. */
  readonly iconColor?: string;
}

/** One copyable step in the "Use the NeMo CLI" snippets. */
export interface TerminalSnippet {
  readonly label?: string;
  readonly code: string;
}

/** A prompt chip: a bare string is both label and prompt; an object shows `label` but fills `prompt`. */
export type PromptExample = string | { readonly label: string; readonly prompt: string };

export interface DescribeWithAiHeroProps {
  readonly disabled?: boolean;
  /** One line under the heading, saying what the prompt is for. */
  readonly description?: string;
  readonly placeholder: string;
  /** Prompts that fill the box when clicked. */
  readonly examples?: readonly PromptExample[];
  readonly onSubmit: (prompt: string) => void;
}

export interface TerminalCreateSectionProps {
  /** Singular, lowercase entity name for the heading, e.g. "fine-tuning job". */
  readonly entity: string;
  readonly cliSnippets: readonly TerminalSnippet[];
  /** The prompt a user pastes into a local coding agent. */
  readonly agentPrompt: string;
}

export interface ScratchSectionProps {
  readonly entity: string;
  readonly disabled?: boolean;
  readonly onStartFromScratch: () => void;
}

export interface TemplateListProps {
  readonly templates: readonly CreateTemplate[];
  readonly onSelectTemplate: (templateId: string) => void;
  readonly disabled?: boolean;
  readonly pendingTemplate?: { readonly id: string; readonly label: string };
}

/** A link shown as a small button under the intro. */
export interface IntroAction {
  readonly label: string;
  readonly href: string;
  /** Renders as the primary (brand) button; the rest are secondary. */
  readonly primary?: boolean;
}

/** The title block at the top of the left column. */
export interface IntroProps {
  readonly title: string;
  readonly description: string;
  readonly actions?: readonly IntroAction[];
}

/** Everything the "New <entity>" view needs. The layout fixes the structure; routes supply this. */
export interface NewEntityViewProps {
  /** Singular, lowercase entity name, e.g. "fine-tuning job". */
  readonly entity: string;
  readonly intro?: IntroProps;
  readonly ai: DescribeWithAiHeroProps;
  readonly terminal: Pick<TerminalCreateSectionProps, 'cliSnippets' | 'agentPrompt'>;
  readonly templates: readonly CreateTemplate[];
  readonly onSelectTemplate: (templateId: string) => void;
  readonly onStartFromScratch: () => void;
  /** Shown above both columns, e.g. a setup error. */
  readonly slotBanner?: ReactNode;
  /** Locks every way in, while one of them is being set up. */
  readonly disabled?: boolean;
  /** The template being set up: its card shows `label` and a spinner. */
  readonly pendingTemplate?: { readonly id: string; readonly label: string };
}
