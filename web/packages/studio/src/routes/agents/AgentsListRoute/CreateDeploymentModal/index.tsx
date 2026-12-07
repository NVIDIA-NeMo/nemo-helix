// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { zodResolver } from '@hookform/resolvers/zod';
import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { ControlledSelect } from '@nemo/common/src/components/form/ControlledSelect';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { FormModal, type FormModalProps } from '@nemo/common/src/components/FormModal';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { sanitizeEntityName, toValidEntityName } from '@nemo/common/src/utils/entityName';
import {
  getAgentsListDeploymentsQueryKey,
  useAgentsCreateDeployment,
} from '@nemo/sdk/generated/agents/agent-deployments';
import { useAgentsListAgents } from '@nemo/sdk/generated/agents/agents';
import { Accordion, Block, Stack, Text } from '@nvidia/foundations-react-core';
import { buildThenDeployNavigation } from '@studio/api/agents/buildThenDeploy';
import {
  type DeploymentPlan,
  deploymentTargetFormSchema,
} from '@studio/api/agents/deploymentTarget';
import { useDeploymentTarget } from '@studio/api/agents/useDeploymentTarget';
import {
  DeploymentModesError,
  DeploymentTargetFields,
} from '@studio/components/DeploymentTargetFields';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useEffect, useRef, useState } from 'react';
import { type SubmitHandler, useForm } from 'react-hook-form';
import { useNavigate } from 'react-router';
import { z } from 'zod';

// Whether a container deployment needs an image depends on the server's configured
// default, which only the server knows. It rejects the request; we surface that.
const deploymentFormSchema = deploymentTargetFormSchema.extend({
  name: z
    .string()
    .superRefine((value, ctx) => {
      if (!value) return;
      if (sanitizeEntityName(value) === undefined) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: 'Name must start with a letter and be at least 2 characters.',
        });
      }
    })
    .transform((value) => (value ? toValidEntityName(value, value) : value)),
  agent: z.string().min(1, 'Agent is required'),
});

type DeploymentFormData = z.infer<typeof deploymentFormSchema>;

const makeDefaultValues = (agent: string | undefined): DeploymentFormData => ({
  ...deploymentTargetFormSchema.parse({}),
  name: '',
  agent: agent ?? '',
});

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

  const {
    control,
    reset: resetForm,
    handleSubmit,
    watch,
    formState: { errors, isSubmitted, touchedFields },
  } = useForm({
    resolver: zodResolver(deploymentFormSchema),
    defaultValues: makeDefaultValues(agentProp),
    disabled: isPending,
    mode: 'onTouched',
  });
  const deploymentMode = watch('deploymentMode');
  const selectedAgent = watch('agent');
  const rawDeploymentName = watch('name');
  const deploymentPreview = rawDeploymentName ? toValidEntityName(rawDeploymentName, '') : '';
  const nameError = touchedFields.name || isSubmitted ? errors.name?.message : undefined;

  const target = useDeploymentTarget(workspace, { enabled: open, agent: selectedAgent });
  const noDeployableMode = !target.canDeploy && !target.isLoading && !target.discoveryError;
  const hasImageMode = target.modes.some((mode) => mode !== 'subprocess');
  const subprocessUnavailable = target.canDeploy && !target.modes.includes('subprocess');
  const buildImageFirst =
    deploymentMode !== 'subprocess' &&
    target.resolveImageSource(deploymentMode, watch('imageSource')) === 'build';

  // Subprocess covers the common case, so the container options start collapsed.
  const [advancedOpen, setAdvancedOpen] = useState<string | undefined>();

  // Without subprocess the runtime is a container one, so it shouldn't stay hidden.
  useEffect(() => {
    if (subprocessUnavailable) setAdvancedOpen('advanced');
  }, [subprocessUnavailable]);

  // Seeded on the open transition only, so data arriving later does not wipe what the user typed.
  const wasOpen = useRef(open);
  useEffect(() => {
    if (open && !wasOpen.current) {
      resetForm(makeDefaultValues(agentProp));
      setAdvancedOpen(subprocessUnavailable ? 'advanced' : undefined);
    }
    wasOpen.current = open;
  }, [open, agentProp, resetForm, subprocessUnavailable]);

  const resetAndClose = () => {
    resetMutation();
    resetForm(makeDefaultValues(agentProp));
    onClose();
  };

  const deploy = (formData: DeploymentFormData, plan: DeploymentPlan) => {
    if (plan.buildImage) {
      resetAndClose();
      navigate(
        ...buildThenDeployNavigation(workspace, formData.agent, {
          mode: plan.mode,
          deploymentName: formData.name || undefined,
          ...(plan.registry ? { registry: plan.registry } : {}),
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
          label="Deployment Name (optional)"
          formFieldProps={{
            slotHelp: nameError ? undefined : deploymentPreview ? (
              <>
                Your deployment will be created as{' '}
                <span className="text-primary">{deploymentPreview}</span>
              </>
            ) : undefined,
            slotError: nameError,
            status: nameError ? 'error' : undefined,
          }}
        />
        {/* Runtime and image are the container path, so they sit behind a disclosure,
            and are absent when the platform runs no container mode. */}
        {hasImageMode ? (
          <Accordion
            className="[&>div]:border-b-0"
            value={advancedOpen}
            onValueChange={setAdvancedOpen}
            items={[
              {
                value: 'advanced',
                chevronPosition: 'start',
                slotTrigger: `${advancedOpen === 'advanced' ? 'Hide' : 'Show'} Advanced`,
                slotContent: (
                  <Block className="pt-density-md">
                    <DeploymentTargetFields
                      workspace={workspace}
                      agentName={selectedAgent || null}
                      target={target}
                      control={control}
                      disabled={isPending}
                    />
                  </Block>
                ),
              },
            ]}
          />
        ) : null}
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
      </Stack>
    </FormModal>
  );
};
