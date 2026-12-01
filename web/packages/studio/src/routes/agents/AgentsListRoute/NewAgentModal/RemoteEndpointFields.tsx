// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledSelect } from '@nemo/common/src/components/form/ControlledSelect';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import type { UseControllerComponentProps } from '@nemo/common/src/types';
import { Banner, Stack } from '@nvidia/foundations-react-core';
import {
  REMOTE_AGENT_API_TYPE_LABELS,
  REMOTE_AGENT_API_TYPES,
  remoteBaseUrlProblem,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/remote';
import { type FC, type ReactNode, useState } from 'react';
import { useController } from 'react-hook-form';

type ControllerProps = UseControllerComponentProps['useControllerProps'];

const API_TYPE_ITEMS = REMOTE_AGENT_API_TYPES.map((apiType) => ({
  value: apiType,
  children: REMOTE_AGENT_API_TYPE_LABELS[apiType],
}));

interface RemoteEndpointFieldsProps {
  baseUrlControllerProps: ControllerProps;
  apiTypeControllerProps: ControllerProps;
  modelControllerProps: ControllerProps;
  nameField: ReactNode;
  modelPlaceholder: string;
}

export const RemoteEndpointFields: FC<RemoteEndpointFieldsProps> = ({
  baseUrlControllerProps,
  apiTypeControllerProps,
  modelControllerProps,
  nameField,
  modelPlaceholder,
}) => {
  const [baseUrlBlurred, setBaseUrlBlurred] = useState(false);
  const {
    field: { value: baseUrl },
  } = useController(baseUrlControllerProps);
  const baseUrlError = baseUrlBlurred ? remoteBaseUrlProblem(baseUrl ?? '') : undefined;

  return (
    <Stack gap="density-md">
      <Banner kind="inline" status="info">
        Registers an agent already running elsewhere. The endpoint must stream Server-Sent Events.
        Endpoints that need an API key are not supported here yet.
      </Banner>
      <ControlledTextInput
        label="Base URL"
        placeholder="https://agent.example.com/v1"
        useControllerProps={baseUrlControllerProps}
        formFieldProps={{
          slotInfo: "The endpoint's API root, including /v1.",
          slotError: baseUrlError,
          status: baseUrlError ? 'error' : undefined,
        }}
        attributes={{ Input: { onBlur: () => setBaseUrlBlurred(true) } }}
      />
      <ControlledSelect
        aria-label="API type"
        items={API_TYPE_ITEMS}
        useControllerProps={apiTypeControllerProps}
        formFieldProps={{ slotLabel: 'API type' }}
      />
      {nameField}
      <ControlledTextInput
        label="Model"
        placeholder={modelPlaceholder}
        useControllerProps={modelControllerProps}
        formFieldProps={{
          slotInfo: 'The model name the endpoint expects. Defaults to the agent name.',
        }}
      />
    </Stack>
  );
};
