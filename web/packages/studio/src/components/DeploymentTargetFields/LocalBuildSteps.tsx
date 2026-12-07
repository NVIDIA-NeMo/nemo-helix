// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CodeSnippet, Stack, Text } from '@nvidia/foundations-react-core';
import type { DeploymentMode } from '@studio/api/agents/useDeploymentModes';
import { useClusterInfo } from '@studio/api/clusterInfo';
import type { FC } from 'react';

interface LocalBuildStepsProps {
  workspace: string;
  agentName: string;
  mode: DeploymentMode;
}

/** CLI steps to build and deploy an image on a platform that can't build one. */
export const LocalBuildSteps: FC<LocalBuildStepsProps> = ({ workspace, agentName, mode }) => {
  const { data: clusterInfo } = useClusterInfo();
  const publishes = mode === 'k8s';
  const architecture = clusterInfo?.architecture;
  const releaseVersion = clusterInfo?.releaseVersion;
  const replacements = [
    publishes ? 'REGISTRY with your registry (without https://)' : undefined,
    architecture ? undefined : "PLATFORM with your nodes' platform, e.g. linux/amd64",
    releaseVersion
      ? undefined
      : "VERSION with the published nemo-helix release closest to this platform's",
  ].filter((replacement) => replacement !== undefined);
  const command = [
    'nemo agents package --agent agent.yaml',
    `--platform ${architecture ?? 'PLATFORM'}`,
    `--nemo-version ${releaseVersion ?? 'VERSION'}`,
    publishes ? '--publish --registry REGISTRY' : undefined,
  ]
    .filter((part) => part !== undefined)
    .join(' ');
  return (
    <Stack gap="density-sm">
      <Text className="text-secondary" kind="body/regular/sm">
        This platform can&apos;t build images, because it doesn&apos;t register a subprocess job
        profile. Build the image yourself from the agent&apos;s directory
        {replacements.length > 0 ? `, replacing ${replacements.join('; ')}` : ''}:
      </Text>
      <CodeSnippet language="bash" value={command} />
      <Text className="text-secondary" kind="body/regular/sm">
        Then enter the tag it prints as the Container Image above, or deploy from the CLI:
      </Text>
      <CodeSnippet
        language="bash"
        value={`nemo agents deploy --agent ${agentName} --workspace ${workspace} --mode ${mode} --image IMAGE`}
      />
    </Stack>
  );
};
