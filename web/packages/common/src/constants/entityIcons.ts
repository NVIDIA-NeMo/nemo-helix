// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { NvidiaGuiIconProps } from '@nemo/icons';
import {
  Robot,
  CubeStack,
  ChartBar,
  Collection,
  Db,
  DocumentCheckmark,
  Beaker,
  FolderOpen,
  LayoutList,
  ListCheckmark,
  ScmCompare,
  Lightbulb,
  ChartTree,
  LockClosed,
  ListBullet,
  NeuralNetwork,
  Rocket,
  Secure,
  Sliders,
  Generate,
  Profile,
  ProfileGroup,
  Route,
  Faders,
  ChatMulti,
  Paperclip,
  Book,
  Clock,
} from '@nemo/icons/icons';
import type { FC } from 'react';

/**
 * The single canonical glyph for every entity Studio represents.
 *
 * One entity means one icon, everywhere it appears — sidebar nav, route header,
 * empty state, primary CTA. Import from here rather than reaching for
 * `@nemo/icons/icons` at the callsite: a locally chosen glyph is how the surfaces
 * drifted apart in the first place (ASTD-447).
 *
 * Choosing a glyph for a new entity:
 * - Reuse the parent's glyph for a sub-entity the user reads as part of the
 *   parent (`guardrails` / `guardrailChecks`), or the parent's family where the
 *   two are genuinely distinct (`telemetryTraces` / `telemetrySpans`).
 * - Never reuse a glyph already spoken for by an *unrelated* entity. Two
 *   unrelated entities on one glyph means neither one owns it.
 *
 * Not every entity here has an empty state yet — this map is the superset, and
 * `ENTITY_EMPTY_STATES` covers whichever subset has migrated onto
 * {@link EntityEmptyState}.
 */
export const ENTITY_ICONS = {
  // Agents
  agents: Robot,
  // Monitor runs are agent telemetry, so they share the span glyph.
  agentMonitorRuns: ListBullet,
  agentSchedules: Clock,
  agentScheduleRuns: Clock,
  // Every run that tunes an agent — parameter sweeps, insight loops.
  agentOptimizations: Sliders,
  // A study's individual trials are read as part of the study, so they take its glyph.
  optimizationTrials: Sliders,

  // Models
  baseModels: CubeStack,
  customModels: Faders,
  deployments: Rocket,
  virtualModels: Route,
  inferenceProviders: NeuralNetwork,

  // Data
  datasets: Db,
  filesets: FolderOpen,
  filesetFiles: FolderOpen,
  anonymizerJobs: Profile,
  dataDesignerJobs: LayoutList,
  // A job's output is read as part of the job, so it takes the job's glyph.
  dataDesignerJobOutput: LayoutList,
  safeSynthesizerJobs: Generate,

  // Governance. A config and its tests are one thing to the user, so the tests
  // take the config's glyph rather than a second shield.
  guardrails: Secure,
  guardrailChecks: Secure,

  // Evaluation
  evaluationResults: ChartBar,
  agentEvaluations: ChartBar,
  evaluationSessions: ChartBar,
  experiments: Beaker,
  insightExperiments: Beaker,
  evalComparison: ScmCompare,
  // A taskset is the stored group of tasks an evaluation run scores.
  tasksets: Collection,
  // A task is one scored unit of work: an instruction plus how it is graded.
  tasks: DocumentCheckmark,

  // Observability
  optimizerInsights: Lightbulb,
  telemetryTraces: ChartTree,
  insightTraces: ChartTree,
  telemetrySpans: ListBullet,
  agentSessions: ChatMulti,

  // NeMo Assistant. In-app chat surfaces rather than platform entities — they
  // have no CLI equivalent, so they carry copy and a glyph but no bridge.
  assistantSessions: ChatMulti,
  assistantArtifacts: Paperclip,
  assistantSkills: Book,

  // System
  jobs: ListCheckmark,
  recentJobs: ListCheckmark,
  secrets: LockClosed,
  members: ProfileGroup,
} as const satisfies Record<string, FC<Omit<NvidiaGuiIconProps, 'iconName'>>>;

/** Every entity with a canonical icon. A superset of the empty-state registry. */
export type EntityKey = keyof typeof ENTITY_ICONS;
