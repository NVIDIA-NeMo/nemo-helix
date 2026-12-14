// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { UseControllerComponentProps } from '@nemo/common/src/types';
import { Stack } from '@nvidia/foundations-react-core';
import type { DeployOnCreate } from '@studio/api/agents/useDeployOnCreate';
import {
  DeploymentModesError,
  DeploymentTargetFields,
} from '@studio/components/DeploymentTargetFields';
import type { FC } from 'react';

interface DeployOnCreateFieldsProps {
  deployOnCreate: DeployOnCreate;
  /** A form whose schema includes `deployOnCreateFormSchema`. */
  control: UseControllerComponentProps['useControllerProps']['control'];
}

/** The deployment target for a flow that creates an agent and then deploys it. */
export const DeployOnCreateFields: FC<DeployOnCreateFieldsProps> = ({
  deployOnCreate: { workspace, target },
  control,
}) => {
  if (!target.canDeploy && !target.isLoading && !target.discoveryError) {
    return null;
  }

  return (
    <Stack gap="density-md">
      {target.canDeploy ? (
        <DeploymentTargetFields
          workspace={workspace}
          agentName={null}
          target={target}
          control={control}
        />
      ) : null}
      <DeploymentModesError
        target={target}
        hint="The agent will be created without being deployed. Retry to deploy it."
      />
    </Stack>
  );
};
