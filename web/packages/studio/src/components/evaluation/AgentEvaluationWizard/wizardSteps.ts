// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  MODE_DEFAULT,
  type MODE_EXPERIMENT,
} from '@studio/components/evaluation/submitEvaluationJob';

/** One screen of the Run Evaluation wizard. */
export type WizardStep = 'start' | 'configuration' | 'evaluation';

export type EvaluationMode = typeof MODE_DEFAULT | typeof MODE_EXPERIMENT;

export const stepsFor = (mode: EvaluationMode): WizardStep[] =>
  mode === MODE_DEFAULT ? ['start', 'configuration', 'evaluation'] : ['start', 'evaluation'];

/** Label shown under each step's dot in the stepper. */
export const stepHeading = (step: WizardStep): string => {
  switch (step) {
    case 'start':
      return 'Begin';
    case 'configuration':
      return 'Configuration';
    case 'evaluation':
      return 'Run Evaluation';
  }
};

export const stepIndex = (steps: WizardStep[], step: WizardStep): number => steps.indexOf(step);

export const nextStep = (steps: WizardStep[], step: WizardStep): WizardStep =>
  steps[Math.min(stepIndex(steps, step) + 1, steps.length - 1)];

export const previousStep = (steps: WizardStep[], step: WizardStep): WizardStep =>
  steps[Math.max(stepIndex(steps, step) - 1, 0)];

export const isLastStep = (steps: WizardStep[], step: WizardStep): boolean =>
  stepIndex(steps, step) === steps.length - 1;
