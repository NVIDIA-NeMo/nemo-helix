// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { useAgentsListDeploymentModes } from '@nemo/sdk/generated/agents/agent-deployments';
import { useAgentsGetAgent } from '@nemo/sdk/generated/agents/agents';
import {
  type DeploymentTargetFormData,
  type DeploymentOptions,
  type DeploymentPlan,
  type ImageSource,
  isMissingImage,
  listImageSources,
  planDeployment,
  resolveImageSource,
  resolveMode,
} from '@studio/api/agents/deploymentTarget';
import {
  type DeploymentMode,
  IMAGE_DEPLOYMENT_MODES,
  toDeploymentModes,
} from '@studio/api/agents/useDeploymentModes';
import { useImageBuildsUnsupported } from '@studio/api/agents/useImageBuildsUnsupported';
import { usePackageAgent } from '@studio/api/agents/usePackageAgent';
import { AGENT_CONTAINER_DEPLOYMENTS_ENABLED } from '@studio/constants/environment';
import { useMemo } from 'react';

const OFFERED_MODES: readonly DeploymentMode[] = AGENT_CONTAINER_DEPLOYMENTS_ENABLED
  ? ['subprocess', ...IMAGE_DEPLOYMENT_MODES]
  : ['subprocess'];

export interface DeploymentTarget {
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
  /** A container runtime with no image to run: none built, chosen, or defaulted. */
  missingImage: (choice: DeploymentTargetFormData) => boolean;
  plan: (choice: DeploymentTargetFormData) => DeploymentPlan;
}

/** What a deployment can run on and where its image comes from, shared by every deploy flow. */
export const useDeploymentTarget = (
  workspace: string,
  { enabled, agent }: { enabled: boolean; agent: string | null }
): DeploymentTarget => {
  const agentName = agent ?? '';
  const hasAgent = enabled && Boolean(agent);
  const imageBuildsUnsupported = useImageBuildsUnsupported();
  const {
    data: modesData,
    isError,
    error: modesError,
    isRefetching: isRetrying,
    refetch,
  } = useAgentsListDeploymentModes(workspace, { query: { enabled } });

  const { data: agentDetails, isLoading: isAgentLoading } = useAgentsGetAgent(
    workspace,
    agentName,
    { query: { enabled: hasAgent } }
  );
  // A new agent is created from a Fabric config, so it can always be packaged.
  const isFabricAgent = agent === null || agentDetails?.config_format === FABRIC_CONFIG_FORMAT;
  const canBuild = isFabricAgent && !imageBuildsUnsupported;

  const lastBuild = usePackageAgent({ workspace, agentName, enabled: hasAgent });
  const latestImage = lastBuild.isComplete ? lastBuild.image : undefined;
  const latestPublished = lastBuild.isComplete ? lastBuild.published : undefined;

  return useMemo<DeploymentTarget>(() => {
    const modeState = toDeploymentModes(modesData, isError);
    const ready = modeState.status === 'ready';
    const modes = ready ? OFFERED_MODES.filter((mode) => modeState.enabled.includes(mode)) : [];
    const options: DeploymentOptions = {
      modes,
      withoutImage: ready ? modeState.withoutImage : [],
      imageSources: listImageSources(canBuild, latestImage),
      latestImage,
      latestPublished,
    };
    return {
      modes,
      isLoading: modeState.status === 'loading',
      canDeploy: modes.length > 0,
      discoveryError:
        modeState.status === 'unknown'
          ? (modesError && getErrorMessage(modesError)) || 'unknown error'
          : null,
      isRetrying,
      retry: () => void refetch(),
      hasDefaultImage: (mode) => options.withoutImage.includes(mode),
      imageSources: options.imageSources,
      resolveImageSource: (mode, chosen) => resolveImageSource(options, mode, chosen),
      latestImage,
      latestBuiltAt: lastBuild.restoredAt,
      showLocalBuildSteps: isFabricAgent && imageBuildsUnsupported,
      blocksSubmit: (mode) =>
        modes.length === 0 || (resolveMode(modes, mode) !== 'subprocess' && isAgentLoading),
      plan: (choice) => planDeployment(options, choice),
      missingImage: (choice) => isMissingImage(options, choice),
    };
  }, [
    modesData,
    isError,
    modesError,
    isRetrying,
    refetch,
    canBuild,
    isFabricAgent,
    imageBuildsUnsupported,
    isAgentLoading,
    latestImage,
    latestPublished,
    lastBuild.restoredAt,
  ]);
};
