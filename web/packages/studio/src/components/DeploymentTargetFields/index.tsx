// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { UseControllerComponentProps } from '@nemo/common/src/types';
import { Banner, Button, Stack } from '@nvidia/foundations-react-core';
import type { DeploymentTarget } from '@studio/api/agents/useDeploymentTarget';
import { DeploymentModeSelect } from '@studio/components/DeploymentModeSelect';
import { ImageSourceFields } from '@studio/components/DeploymentTargetFields/ImageSourceFields';
import { type FC, type ReactNode, useEffect } from 'react';
import { useController } from 'react-hook-form';

type FormControl = UseControllerComponentProps['useControllerProps']['control'];

export const DeploymentModesError: FC<{ target: DeploymentTarget; hint?: ReactNode }> = ({
  target: { discoveryError, isRetrying, retry },
  hint,
}) =>
  discoveryError ? (
    <Banner
      kind="inline"
      status="error"
      slotActions={
        <Button kind="secondary" size="small" disabled={isRetrying} onClick={retry}>
          {isRetrying ? 'Retrying…' : 'Retry'}
        </Button>
      }
    >
      Could not load the available runtimes: {discoveryError}.{hint ? <> {hint}</> : null}
    </Banner>
  ) : null;

interface DeploymentTargetFieldsProps {
  workspace: string;
  /** The agent being deployed, or null for one that does not exist yet. */
  agentName: string | null;
  target: DeploymentTarget;
  /** A form whose schema includes `deploymentTargetFormSchema`. */
  control: FormControl;
  disabled?: boolean;
}

/** Runtime picker and, for a container runtime, where its image comes from. */
export const DeploymentTargetFields: FC<DeploymentTargetFieldsProps> = ({
  workspace,
  agentName,
  target,
  control,
  disabled,
}) => {
  const {
    field: { value: mode, onChange: setMode },
  } = useController({ control, name: 'deploymentMode' });
  const {
    field: { value: chosenSource, onChange: setSource, disabled: formDisabled },
  } = useController({ control, name: 'imageSource' });
  const {
    field: { value: image, onChange: setImage },
  } = useController({ control, name: 'image' });
  const {
    field: { value: registry, onChange: setRegistry },
  } = useController({ control, name: 'registry' });
  const { modes, isLoading } = target;

  // The platform can turn the default runtime off, so the first one it offers stands in.
  useEffect(() => {
    const firstMode = modes.at(0);
    if (firstMode && !modes.includes(mode)) {
      setMode(firstMode);
    }
  }, [modes, mode, setMode]);

  // Nothing to choose until a container runtime is on offer.
  const hasChoice = modes.some((option) => option !== 'subprocess');

  return (
    <Stack gap="density-lg">
      {hasChoice ? (
        <DeploymentModeSelect
          useControllerProps={{ control, name: 'deploymentMode' }}
          modes={modes}
          loading={isLoading}
          formFieldProps={{
            slotInfo:
              'Use Docker for a local container image or Kubernetes for a cluster deployment.',
          }}
        />
      ) : null}
      {mode !== 'subprocess' && !target.blocksSubmit(mode) ? (
        <ImageSourceFields
          workspace={workspace}
          agentName={agentName || 'AGENT'}
          mode={mode}
          sources={target.imageSources}
          source={target.resolveImageSource(mode, chosenSource)}
          onSourceChange={setSource}
          image={image ?? ''}
          onImageChange={(value) => {
            setImage(value);
            setSource('custom');
          }}
          registry={registry ?? ''}
          onRegistryChange={setRegistry}
          latestImage={target.latestImage}
          latestBuiltAt={target.latestBuiltAt}
          hasDefaultImage={target.hasDefaultImage(mode)}
          showLocalBuildSteps={target.showLocalBuildSteps}
          disabled={disabled || formDisabled}
        />
      ) : null}
    </Stack>
  );
};
