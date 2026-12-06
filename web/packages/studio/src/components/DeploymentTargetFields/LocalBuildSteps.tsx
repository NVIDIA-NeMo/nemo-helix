// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CodeSnippet, Stack, Text } from '@nvidia/foundations-react-core';
import type { DeploymentMode } from '@studio/api/agents/useDeploymentModes';
import type { FC } from 'react';

interface LocalBuildStepsProps {
  workspace: string;
  agentName: string;
  mode: DeploymentMode;
}

/** CLI steps to build and deploy an image on a platform that can't build one. */
export const LocalBuildSteps: FC<LocalBuildStepsProps> = ({ workspace, agentName, mode }) => {
  const publishes = mode === 'k8s';
  return (
    <Stack gap="density-sm">
      <Text className="text-secondary" kind="body/regular/sm">
        This platform can&apos;t build images, because it doesn&apos;t register a subprocess job
        profile. Build the image yourself from the agent&apos;s directory
        {publishes ? ', replacing REGISTRY with your registry' : ''}:
      </Text>
      <CodeSnippet
        language="bash"
        value={`nemo agents package --agent agent.yaml${publishes ? ' --publish --registry REGISTRY' : ''}`}
      />
      <Text className="text-secondary" kind="body/regular/sm">
        Then enter the tag it printed below, or deploy from the CLI:
      </Text>
      <CodeSnippet
        language="bash"
        value={`nemo agents deploy --agent ${agentName} --workspace ${workspace} --mode ${mode} --image IMAGE`}
      />
    </Stack>
  );
};
