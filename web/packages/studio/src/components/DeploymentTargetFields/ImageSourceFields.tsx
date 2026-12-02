// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CopyButton } from '@nemo/common/src/components/CopyButton';
import { useRelativeTimeSince } from '@nemo/common/src/components/RelativeTime';
import {
  CodeSnippetActions,
  CodeSnippetCode,
  CodeSnippetRoot,
  FormField,
  RadioGroup,
  Stack,
  Text,
  TextInput,
} from '@nvidia/foundations-react-core';
import type { DeploymentMode } from '@studio/api/agents/useDeploymentModes';
import type { ImageSource } from '@studio/api/agents/useDeploymentTarget';
import type { FC, ReactNode } from 'react';

const CommandSnippet: FC<{ command: string }> = ({ command }) => (
  <CodeSnippetRoot>
    <CodeSnippetActions>
      <CopyButton text={command} color="neutral" kind="tertiary" size="tiny" />
    </CodeSnippetActions>
    <CodeSnippetCode value={command} language="bash" />
  </CodeSnippetRoot>
);

const LocalBuildSteps: FC<{ workspace: string; agentName: string; mode: DeploymentMode }> = ({
  workspace,
  agentName,
  mode,
}) => {
  const publishes = mode === 'k8s';
  return (
    <Stack gap="density-sm">
      <Text className="text-secondary" kind="body/regular/sm">
        This platform can&apos;t build images, because it doesn&apos;t register a subprocess job
        profile. Build the image yourself from the agent&apos;s directory
        {publishes ? ', replacing REGISTRY with your registry' : ''}:
      </Text>
      <CommandSnippet
        command={`nemo agents package --agent agent.yaml${publishes ? ' --publish --registry REGISTRY' : ''}`}
      />
      <Text className="text-secondary" kind="body/regular/sm">
        Then enter the tag it printed below, or deploy from the CLI:
      </Text>
      <CommandSnippet
        command={`nemo agents deploy --agent ${agentName} --workspace ${workspace} --mode ${mode} --image IMAGE`}
      />
    </Stack>
  );
};

const Option: FC<{ label: string; description: ReactNode }> = ({ label, description }) => (
  <Stack gap="0">
    <Text kind="body/regular/sm">{label}</Text>
    <Text className="text-secondary" kind="body/regular/xs">
      {description}
    </Text>
  </Stack>
);

// Plain text, so the age takes the option description's size rather than RelativeTime's.
const BuiltAgo: FC<{ at: number }> = ({ at }) => (
  <> · built {useRelativeTimeSince(new Date(at).toISOString())}</>
);

interface ImageSourceFieldsProps {
  workspace: string;
  agentName: string;
  mode: DeploymentMode;
  sources: readonly ImageSource[];
  source: ImageSource;
  onSourceChange: (source: ImageSource) => void;
  image: string;
  onImageChange: (image: string) => void;
  registry: string;
  onRegistryChange: (registry: string) => void;
  latestImage?: string;
  latestBuiltAt?: number;
  /** The platform has a default image for this mode, so an empty one is accepted. */
  hasDefaultImage: boolean;
  showLocalBuildSteps: boolean;
  disabled?: boolean;
}

/** Where a container deployment's image comes from: built for it now, or one already packaged. */
export const ImageSourceFields: FC<ImageSourceFieldsProps> = ({
  workspace,
  agentName,
  mode,
  sources,
  source,
  onSourceChange,
  image,
  onImageChange,
  registry,
  onRegistryChange,
  latestImage,
  latestBuiltAt,
  hasDefaultImage,
  showLocalBuildSteps,
  disabled,
}) => {
  const options: Record<ImageSource, ReactNode> = {
    build: (
      <Option
        label="Build from this agent"
        description="Builds an image, then deploys it. Takes a few minutes."
      />
    ),
    latest: (
      <Option
        label="Use last built image"
        description={
          <>
            {latestImage}
            {latestBuiltAt ? <BuiltAgo at={latestBuiltAt} /> : null}
          </>
        }
      />
    ),
    custom: (
      <Option label="Use a specific image" description="Deploys a tag you have already packaged." />
    ),
  };

  return (
    <Stack gap="density-lg">
      <FormField slotLabel="Image">
        <RadioGroup
          name="imageSource"
          value={source}
          disabled={disabled}
          onValueChange={(value) => onSourceChange(value as ImageSource)}
          items={sources.map((value) => ({ value, children: options[value] }))}
        />
      </FormField>
      {source === 'build' && mode === 'k8s' ? (
        <FormField
          slotLabel="Push to registry (optional)"
          slotHelp="The cluster pulls the image from here. The platform host must already be logged in to it."
        >
          <TextInput
            value={registry}
            placeholder="nvcr.io/my-org"
            disabled={disabled}
            onValueChange={onRegistryChange}
          />
        </FormField>
      ) : null}
      {source === 'custom' ? (
        <FormField
          slotLabel="Container Image"
          slotHelp={
            hasDefaultImage
              ? 'Leave empty to use the deployment default.'
              : 'The backend pulls this image using its configured registry credentials.'
          }
        >
          <TextInput
            value={image}
            placeholder="nvcr.io/org/team/agent:tag"
            disabled={disabled}
            onValueChange={onImageChange}
          />
        </FormField>
      ) : null}
      {source === 'custom' && showLocalBuildSteps ? (
        <LocalBuildSteps workspace={workspace} agentName={agentName} mode={mode} />
      ) : null}
    </Stack>
  );
};
