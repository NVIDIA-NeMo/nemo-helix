// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { zodResolver } from '@hookform/resolvers/zod';
import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { ControlledSelect } from '@nemo/common/src/components/form/ControlledSelect';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { FormModal, type FormModalProps } from '@nemo/common/src/components/FormModal';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  ENTITY_NAME_MAX_LENGTH,
  sanitizeEntityName,
  toValidEntityName,
} from '@nemo/common/src/utils/entityName';
import {
  getAgentsListDeploymentsQueryKey,
  useAgentsCreateDeployment,
} from '@nemo/sdk/generated/agents/agent-deployments';
import { useAgentsListEnvironments } from '@nemo/sdk/generated/agents/agent-environments';
import { useAgentsListAgents } from '@nemo/sdk/generated/agents/agents';
import { Banner, Stack, Text } from '@nvidia/foundations-react-core';
import { NO_ENVIRONMENT } from '@studio/api/agents/agentEnvironment';
import { buildThenDeployNavigation } from '@studio/api/agents/buildThenDeploy';
import {
  type DeploymentPlan,
  deploymentTargetFormSchema,
} from '@studio/api/agents/deploymentTarget';
import { useDeploymentTarget } from '@studio/api/agents/useDeploymentTarget';
import { useUnboundMcpEnv } from '@studio/api/agents/useUnboundMcpEnv';
import {
  DeploymentModesError,
  DeploymentTargetFields,
} from '@studio/components/DeploymentTargetFields';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useCallback, useEffect, useRef, useState } from 'react';
import { type SubmitHandler, useForm } from 'react-hook-form';
import { useNavigate } from 'react-router';
import { z } from 'zod';

// Whether a container deployment needs an image depends on the server's configured
// default, which only the server knows. It rejects the request; we surface that.
const deploymentFormSchema = deploymentTargetFormSchema.extend({
  name: z
    .string()
    .superRefine((value, ctx) => {
      if (!value) {
        return;
      }
      if (sanitizeEntityName(value) === undefined) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: 'Name must start with a letter and be at least 2 characters.',
        });
      }
    })
    .transform((value) => (value ? toValidEntityName(value, value) : value)),
  agent: z.string().min(1, 'Agent is required'),
  environment: z.string(),
});

type DeploymentFormData = z.infer<typeof deploymentFormSchema>;

// Same shape the server generates when no name is sent, so the field shows what will be created.
const generateDeploymentName = (agent: string) => {
  const suffix = Array.from(crypto.getRandomValues(new Uint8Array(4)), (byte) =>
    byte.toString(16).padStart(2, '0')
  ).join('');
  const prefix = agent.slice(0, ENTITY_NAME_MAX_LENGTH - suffix.length - 1).replace(/-+$/, '');
  return `${prefix}-${suffix}`;
};

const makeDefaultValues = (agent: string | undefined): DeploymentFormData => ({
  ...deploymentTargetFormSchema.parse({}),
  name: agent ? generateDeploymentName(agent) : '',
  agent: agent ?? '',
  environment: NO_ENVIRONMENT,
});

const UnboundEnvWarning: FC<{ names: string[]; environment?: string }> = ({
  names,
  environment,
}) => (
  <Banner kind="inline" status="warning">
    This agent&apos;s MCP servers read {names.map((name) => `\${${name}}`).join(', ')}, which{' '}
    {environment
      ? `environment '${environment}' does not set`
      : 'no environment is selected to set'}
    . Unless the image sets them, those servers will run without them.
  </Banner>
);

const NameHelp: FC<{ edited: boolean; raw: string; preview: string }> = ({
  edited,
  raw,
  preview,
}) => {
  if (!edited) {
    return <>Generated from the agent name. Edit it to choose your own.</>;
  }
  if (!raw) {
    return <>Leave empty to have one generated.</>;
  }
  if (preview === raw) {
    return null;
  }
  return (
    <>
      Your deployment will be created as <span className="text-primary">{preview}</span>
    </>
  );
};

interface CreateDeploymentModalProps extends Pick<FormModalProps, 'open' | 'onClose'> {
  /** When provided, pre-selects this agent and hides the agent dropdown. */
  agent?: string;
  /** Override the workspace inferred from the current path. */
  workspace: string;
}

export const CreateDeploymentModal: FC<CreateDeploymentModalProps> = ({
  open,
  onClose,
  agent: agentProp,
  workspace,
}) => {
  const toast = useToast();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const { data: agentsResponse, isLoading: isAgentsLoading } = useAgentsListAgents(
    workspace,
    undefined,
    { query: { enabled: open && !agentProp } }
  );
  const agents = agentsResponse?.data ?? [];

  const { data: environmentsResponse, isLoading: isEnvironmentsLoading } =
    useAgentsListEnvironments(workspace, undefined, { query: { enabled: open } });
  const environments = environmentsResponse?.data ?? [];

  const {
    mutateAsync: createDeploymentMutation,
    error: createError,
    isPending,
    reset: resetMutation,
  } = useAgentsCreateDeployment({
    mutation: {
      onSuccess: () => {
        toast.success('Deployment started successfully');
        void queryClient.invalidateQueries({
          queryKey: getAgentsListDeploymentsQueryKey(workspace),
        });
        resetAndClose();
      },
    },
  });

  const [initialValues] = useState(() => makeDefaultValues(agentProp));
  const [generated, setGenerated] = useState({
    agent: initialValues.agent,
    name: initialValues.name,
  });

  const {
    control,
    reset: resetForm,
    handleSubmit,
    watch,
    setValue,
    formState: { errors, isSubmitted, touchedFields },
  } = useForm({
    resolver: zodResolver(deploymentFormSchema),
    defaultValues: initialValues,
    disabled: isPending,
    mode: 'onTouched',
  });
  const deploymentMode = watch('deploymentMode');
  const selectedAgent = watch('agent');
  const rawDeploymentName = watch('name');
  const deploymentPreview = rawDeploymentName ? toValidEntityName(rawDeploymentName, '') : '';
  const nameError = touchedFields.name || isSubmitted ? errors.name?.message : undefined;
  const nameEdited = rawDeploymentName !== generated.name;
  const selectedEnvironmentName = watch('environment');
  const selectedEnvironment = environments.find((env) => env.name === selectedEnvironmentName);
  const unboundEnv = useUnboundMcpEnv(workspace, {
    enabled: open && deploymentMode !== 'subprocess',
    agent: selectedAgent,
    environment: selectedEnvironment,
  });

  // A generated name follows the chosen agent until the user makes it their own.
  useEffect(() => {
    if (nameEdited || !selectedAgent || selectedAgent === generated.agent) {
      return;
    }
    const name = generateDeploymentName(selectedAgent);
    setGenerated({ agent: selectedAgent, name });
    setValue('name', name);
  }, [nameEdited, selectedAgent, generated.agent, setValue]);

  const target = useDeploymentTarget(workspace, { enabled: open, agent: selectedAgent });
  const noDeployableMode = !target.canDeploy && !target.isLoading && !target.discoveryError;
  const buildImageFirst =
    deploymentMode !== 'subprocess' &&
    target.resolveImageSource(deploymentMode, watch('imageSource')) === 'build';

  // Seeded on the open transition only, so data arriving later does not wipe what the user typed.
  const seedForm = useCallback(() => {
    const values = makeDefaultValues(agentProp);
    setGenerated({ agent: values.agent, name: values.name });
    resetForm(values);
  }, [agentProp, resetForm]);

  const wasOpen = useRef(open);
  useEffect(() => {
    if (open && !wasOpen.current) {
      seedForm();
    }
    wasOpen.current = open;
  }, [open, seedForm]);

  const resetAndClose = () => {
    resetMutation();
    seedForm();
    onClose();
  };

  const deploy = (formData: DeploymentFormData, plan: DeploymentPlan) => {
    const environment =
      formData.environment === NO_ENVIRONMENT ? undefined : `${workspace}/${formData.environment}`;
    if (plan.buildImage) {
      resetAndClose();
      navigate(
        ...buildThenDeployNavigation(workspace, formData.agent, {
          mode: plan.mode,
          deploymentName: formData.name || undefined,
          ...(plan.registry ? { registry: plan.registry } : {}),
          ...(environment ? { environment } : {}),
        })
      );
      return Promise.resolve();
    }
    return createDeploymentMutation({
      workspace,
      data: {
        agent: formData.agent,
        ...(formData.name ? { name: formData.name } : {}),
        deployment_mode: plan.mode,
        ...(plan.image ? { image: plan.image } : {}),
        ...(environment ? { environment } : {}),
      },
    });
  };

  const onSubmit: SubmitHandler<DeploymentFormData> = async (formData) => {
    try {
      await deploy(formData, target.plan(formData));
    } catch {
      // Error displayed via errorText prop
    }
  };

  // The server owns whether an image is required, so its message has to reach the user.
  const errorMessage = createError ? getErrorMessage(createError, 'An error occurred') : undefined;

  return (
    <FormModal
      open={open}
      onClose={resetAndClose}
      title="Deploy Agent"
      submitButtonText={buildImageFirst ? 'Build image and deploy' : 'Deploy'}
      onSubmit={handleSubmit(onSubmit)}
      disabled={isPending}
      loading={isPending}
      submitDisabled={noDeployableMode || target.blocksSubmit(deploymentMode)}
      errorText={errorMessage}
    >
      <Stack gap="density-xl">
        {noDeployableMode ? (
          <Text className="text-secondary" kind="body/regular/sm">
            This platform has no deployment mode enabled for agents. Ask your platform admin to
            allow subprocess deployments or configure a Docker or Kubernetes executor.
          </Text>
        ) : null}
        <DeploymentModesError target={target} />
        <ControlledTextInput
          useControllerProps={{ control, name: 'name' }}
          name="name"
          label="Deployment Name"
          formFieldProps={{
            slotHelp: nameError ? undefined : (
              <NameHelp edited={nameEdited} raw={rawDeploymentName} preview={deploymentPreview} />
            ),
            slotError: nameError,
            status: nameError ? 'error' : undefined,
          }}
        />
        <DeploymentTargetFields
          workspace={workspace}
          agentName={selectedAgent || null}
          target={target}
          control={control}
          disabled={isPending}
        />
        {!agentProp && (
          <ControlledSelect
            useControllerProps={{ control, name: 'agent' }}
            loading={isAgentsLoading}
            items={agents.flatMap((agent) =>
              agent.name ? [{ value: agent.name, children: agent.name }] : []
            )}
            formFieldProps={{
              slotLabel: 'Agent',
              slotError: errors.agent?.message,
            }}
          />
        )}
        <ControlledSelect
          useControllerProps={{ control, name: 'environment' }}
          loading={isEnvironmentsLoading}
          items={[
            { value: NO_ENVIRONMENT, children: 'None' },
            ...environments.flatMap((env) =>
              env.name ? [{ value: env.name, children: env.name }] : []
            ),
          ]}
          formFieldProps={{
            slotLabel: 'Environment',
          }}
        />
        {unboundEnv.length > 0 ? (
          <UnboundEnvWarning names={unboundEnv} environment={selectedEnvironment?.name} />
        ) : null}
      </Stack>
    </FormModal>
  );
};
