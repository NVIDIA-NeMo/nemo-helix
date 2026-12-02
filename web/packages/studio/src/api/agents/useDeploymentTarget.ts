// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { useAgentsListDeploymentModes } from '@nemo/sdk/generated/agents/agent-deployments';
import { useAgentsGetAgent } from '@nemo/sdk/generated/agents/agents';
import {
  type DeploymentMode,
  DeploymentModeAvailabilityMode,
  IMAGE_DEPLOYMENT_MODES,
  useDeploymentModes,
} from '@studio/api/agents/useDeploymentModes';
import { useImageBuildsUnsupported } from '@studio/api/agents/useImageBuildsUnsupported';
import { usePackageAgent } from '@studio/api/agents/usePackageAgent';
import { AGENT_CONTAINER_DEPLOYMENTS_ENABLED } from '@studio/constants/environment';
import { useCallback, useMemo } from 'react';
import { z } from 'zod';

const OFFERED_MODES: readonly DeploymentMode[] = AGENT_CONTAINER_DEPLOYMENTS_ENABLED
  ? ['subprocess', ...IMAGE_DEPLOYMENT_MODES]
  : ['subprocess'];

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

export interface DeploymentTarget {
  workspace: string;
  /** The agent being deployed, or null for one that does not exist yet. */
  agent: string | null;
  /** Runtimes this platform runs. Empty while loading or when none can be read. */
  modes: readonly DeploymentMode[];
  isLoading: boolean;
  canDeploy: boolean;
  /** Why the runtimes could not be read, or null. */
  discoveryError: string | null;
  isRetrying: boolean;
  retry: () => void;
  hasDefaultImage: (mode: DeploymentMode) => boolean;
  imageSources: readonly ImageSource[];
  resolveImageSource: (mode: DeploymentMode, chosen?: ImageSource) => ImageSource;
  latestImage?: string;
  latestBuiltAt?: number;
  /** The agent is buildable but the platform has no job profile to build it on. */
  showLocalBuildSteps: boolean;
  blocksSubmit: (mode: DeploymentMode) => boolean;
  plan: (choice: DeploymentTargetFormData) => DeploymentPlan;
}

/** What a deployment can run on and where its image comes from, shared by every deploy flow. */
export const useDeploymentTarget = (
  workspace: string,
  { enabled, agent }: { enabled: boolean; agent: string | null }
): DeploymentTarget => {
  const modeState = useDeploymentModes(workspace, { enabled });
  const imageBuildsUnsupported = useImageBuildsUnsupported();
  const {
    error: modesError,
    isFetching: isRetrying,
    refetch,
  } = useAgentsListDeploymentModes(workspace, { query: { enabled } });

  const { data: agentDetails, isLoading: isAgentLoading } = useAgentsGetAgent(
    workspace,
    agent ?? '',
    { query: { enabled: enabled && Boolean(agent) } }
  );
  // A new agent is created from a Fabric config, so it can always be packaged.
  const isFabricAgent = agent === null || agentDetails?.config_format === FABRIC_CONFIG_FORMAT;
  const canBuild = isFabricAgent && !imageBuildsUnsupported;

  const lastBuild = usePackageAgent({
    workspace,
    agentName: agent ?? '',
    enabled: enabled && Boolean(agent),
  });
  const latestImage = lastBuild.isComplete ? lastBuild.image : undefined;

  const modes = useMemo(
    () =>
      modeState.status === 'ready'
        ? OFFERED_MODES.filter((mode) => modeState.enabled.includes(mode))
        : [],
    [modeState]
  );
  const isLoading = modeState.status === 'loading';
  const discoveryError =
    modeState.status === 'unknown'
      ? (modesError && getErrorMessage(modesError)) || 'unknown error'
      : null;

  const hasDefaultImage = useCallback(
    (mode: DeploymentMode) => modeState.status === 'ready' && modeState.withoutImage.includes(mode),
    [modeState]
  );

  const imageSources = useMemo<ImageSource[]>(
    () => [
      ...(canBuild ? (['build'] as const) : []),
      ...(latestImage ? (['latest'] as const) : []),
      'custom',
    ],
    [canBuild, latestImage]
  );

  // Derived rather than stored, so the choice survives an option that loads late.
  const resolveImageSource = useCallback(
    (mode: DeploymentMode, chosen?: ImageSource): ImageSource => {
      if (chosen && imageSources.includes(chosen)) return chosen;
      if (hasDefaultImage(mode)) return 'custom';
      return imageSources[0] ?? 'custom';
    },
    [imageSources, hasDefaultImage]
  );

  const resolveMode = useCallback(
    (requested: DeploymentMode) =>
      modes.includes(requested) ? requested : (modes[0] ?? requested),
    [modes]
  );

  const blocksSubmit = useCallback(
    (mode: DeploymentMode) =>
      isLoading ||
      discoveryError !== null ||
      (resolveMode(mode) !== 'subprocess' && isAgentLoading),
    [isLoading, discoveryError, isAgentLoading, resolveMode]
  );

  const plan = useCallback(
    ({
      deploymentMode,
      imageSource,
      image,
      registry,
    }: DeploymentTargetFormData): DeploymentPlan => {
      const mode = resolveMode(deploymentMode);
      if (mode === 'subprocess') return { mode, buildImage: false };
      const source = resolveImageSource(mode, imageSource);
      if (source === 'build') {
        const pushTo = registry.trim();
        return {
          mode,
          buildImage: true,
          ...(mode === 'k8s' && pushTo ? { registry: pushTo } : {}),
        };
      }
      const latest = mode === 'k8s' ? (lastBuild.published ?? latestImage) : latestImage;
      const tag = source === 'latest' ? latest : image.trim();
      return { mode, buildImage: false, ...(tag ? { image: tag } : {}) };
    },
    [resolveMode, resolveImageSource, latestImage, lastBuild.published]
  );

  return {
    workspace,
    agent,
    modes,
    isLoading,
    canDeploy: modes.length > 0,
    discoveryError,
    isRetrying,
    retry: useCallback(() => void refetch(), [refetch]),
    hasDefaultImage,
    imageSources,
    resolveImageSource,
    latestImage,
    latestBuiltAt: lastBuild.restoredAt,
    showLocalBuildSteps: isFabricAgent && imageBuildsUnsupported,
    blocksSubmit,
    plan,
  };
};
