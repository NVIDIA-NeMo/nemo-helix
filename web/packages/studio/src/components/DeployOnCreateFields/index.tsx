// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledCheckbox } from '@nemo/common/src/components/form/ControlledCheckbox';
import type { UseControllerComponentProps } from '@nemo/common/src/types';
import { Stack } from '@nvidia/foundations-react-core';
import type { DeployOnCreate } from '@studio/api/agents/useDeployOnCreate';
import {
  DeploymentModesError,
  DeploymentTargetFields,
} from '@studio/components/DeploymentTargetFields';
import type { FC } from 'react';
import { useWatch } from 'react-hook-form';

interface DeployOnCreateFieldsProps {
  deployOnCreate: DeployOnCreate;
  /** A form whose schema includes `deployOnCreateFormSchema`. */
  control: UseControllerComponentProps['useControllerProps']['control'];
}

/** The "Deploy after creating" checkbox and deployment target for a flow that creates an agent. */
export const DeployOnCreateFields: FC<DeployOnCreateFieldsProps> = ({
  deployOnCreate: { target },
  control,
}) => {
  const deploy = useWatch({ control, name: 'deploy' }) as boolean;

  if (!target.canDeploy && !target.isLoading && !target.discoveryError) return null;

  return (
    <Stack gap="density-md">
      <ControlledCheckbox
        useControllerProps={{ control, name: 'deploy' }}
        slotLabel="Deploy after creating"
      />
      {deploy && target.canDeploy ? (
        <DeploymentTargetFields target={target} control={control} />
      ) : null}
      {deploy ? (
        <DeploymentModesError
          target={target}
          hint='Retry, or uncheck "Deploy after creating" to create the agent without deploying it.'
        />
      ) : null}
    </Stack>
  );
};
