// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type DeploymentMode,
  DeploymentModeAvailabilityMode,
} from '@studio/api/agents/useDeploymentModes';
import { z } from 'zod';

export const IMAGE_SOURCES = ['build', 'latest', 'custom'] as const;
export type ImageSource = (typeof IMAGE_SOURCES)[number];

/** Runtime and image fields; merge into a flow's own schema. */
export const deploymentTargetFormSchema = z.object({
  deploymentMode: z.nativeEnum(DeploymentModeAvailabilityMode).default('subprocess'),
  // Unset until the user picks one, so the default can follow the options that load.
  imageSource: z.enum(IMAGE_SOURCES).optional(),
  image: z.string().default(''),
  registry: z.string().default(''),
});

export type DeploymentTargetFormData = z.infer<typeof deploymentTargetFormSchema>;

export type DeploymentPlan =
  | { mode: DeploymentMode; buildImage: true; registry?: string }
  | { mode: DeploymentMode; buildImage: false; image?: string };

export interface DeploymentOptions {
  modes: readonly DeploymentMode[];
  withoutImage: readonly DeploymentMode[];
  imageSources: readonly ImageSource[];
  latestImage?: string;
  latestPublished?: string;
}

export const listImageSources = (canBuild: boolean, latestImage?: string): ImageSource[] => [
  ...(canBuild ? (['build'] as const) : []),
  ...(latestImage ? (['latest'] as const) : []),
  'custom',
];

export const resolveMode = (
  modes: readonly DeploymentMode[],
  requested: DeploymentMode
): DeploymentMode => (modes.includes(requested) ? requested : (modes[0] ?? requested));

// Derived rather than stored, so the choice survives an option that loads late.
export const resolveImageSource = (
  { imageSources, withoutImage }: DeploymentOptions,
  mode: DeploymentMode,
  chosen?: ImageSource
): ImageSource => {
  if (chosen && imageSources.includes(chosen)) {
    return chosen;
  }
  if (withoutImage.includes(mode)) {
    return 'custom';
  }
  return imageSources[0];
};

export const planDeployment = (
  options: DeploymentOptions,
  { deploymentMode, imageSource, image, registry }: DeploymentTargetFormData
): DeploymentPlan => {
  const mode = resolveMode(options.modes, deploymentMode);
  if (mode === 'subprocess') {
    return { mode, buildImage: false };
  }
  const source = resolveImageSource(options, mode, imageSource);
  if (source === 'build') {
    const pushTo = registry.trim();
    return { mode, buildImage: true, ...(mode === 'k8s' && pushTo ? { registry: pushTo } : {}) };
  }
  const tag =
    source === 'latest'
      ? (mode === 'k8s' && options.latestPublished) || options.latestImage
      : image.trim();
  return { mode, buildImage: false, ...(tag ? { image: tag } : {}) };
};

export const isMissingImage = (
  options: DeploymentOptions,
  choice: DeploymentTargetFormData
): boolean => {
  const plan = planDeployment(options, choice);
  return (
    plan.mode !== 'subprocess' &&
    !plan.buildImage &&
    !plan.image &&
    !options.withoutImage.includes(plan.mode)
  );
};
