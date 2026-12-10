// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledSearchableSelect } from '@nemo/common/src/components/form/ControlledSearchableSelect';
import { Button, Divider, Flex, Modal, Stack, Text } from '@nvidia/foundations-react-core';
import { RoleModelSelect } from '@studio/routes/AnonymizerBuilderRoute/components/RoleModelSelect';
import {
  activeRolesForStrategy,
  DETECTOR_GROUP_LABELS,
  DETECTOR_MODEL_HINT,
  DETECTOR_ROLE,
  ROLE_LABELS,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import type { AnonymizerFormData } from '@studio/routes/AnonymizerBuilderRoute/schema';
import { useAnonymizerModels } from '@studio/routes/AnonymizerBuilderRoute/useAnonymizerModels';
import { detectorOptions } from '@studio/routes/AnonymizerBuilderRoute/utils';
import { useCallback, useMemo, useState, type FC } from 'react';
import { useFormContext, useWatch } from 'react-hook-form';

// The entity detector keeps a plain select: its built-in GLiNER2 option is not a model.
export const ModelSettingsSection: FC = () => {
  const { control, getValues, setValue } = useFormContext<AnonymizerFormData>();
  const strategy = useWatch({ control, name: 'strategy' });
  const [copySourceRole, setCopySourceRole] = useState('');
  const [copyConfirmOpen, setCopyConfirmOpen] = useState(false);

  const roles = useMemo(() => activeRolesForStrategy(strategy), [strategy]);
  const llmRoles = useMemo(() => roles.filter((role) => role !== DETECTOR_ROLE), [roles]);
  const { models, items, isLoading, applyModel } = useAnonymizerModels();

  const copyToAllRoles = useCallback(
    (sourceRole: string) => {
      const source = getValues(`roleModels.${sourceRole}`);
      llmRoles
        .filter((role) => role !== sourceRole)
        .forEach((role) => {
          setValue(`roleModels.${role}`, { ...source }, { shouldValidate: true });
        });
    },
    [getValues, llmRoles, setValue]
  );

  const detectorItems = useMemo(() => detectorOptions(items, models), [items, models]);
  const servedModelIds = useMemo(() => new Set(models.map((model) => model.id)), [models]);

  return (
    <Stack gap="density-2xl">
      {roles.map((role, index) => (
        <Stack key={role} gap="density-lg" data-testid={`role-settings-${role}`}>
          {index > 0 ? <Divider orientation="horizontal" width="small" /> : null}
          <Text kind="label/bold/lg">{ROLE_LABELS[role] ?? role}</Text>
          {role === DETECTOR_ROLE ? (
            <ControlledSearchableSelect
              aria-label={ROLE_LABELS[role] ?? role}
              options={detectorItems}
              groupLabels={DETECTOR_GROUP_LABELS}
              isLoading={isLoading}
              triggerPlaceholder="Select a model"
              searchPlaceholder="Search models..."
              emptyMessage={isLoading ? 'Loading models...' : 'No models in this workspace.'}
              onChange={(value) => applyModel(role, value)}
              useControllerProps={{
                name: `roleModels.${role}.modelId`,
                control,
              }}
              formFieldProps={{
                slotLabel: 'Model',
                required: true,
                slotInfo: DETECTOR_MODEL_HINT,
              }}
            />
          ) : (
            <RoleModelSelect
              role={role}
              servedModelIds={servedModelIds}
              providersLoading={isLoading}
              applyModel={applyModel}
              onCopyToAllRoles={() => {
                setCopySourceRole(role);
                setCopyConfirmOpen(true);
              }}
            />
          )}
        </Stack>
      ))}
      <Modal
        portal
        open={copyConfirmOpen}
        onOpenChange={setCopyConfirmOpen}
        slotHeading="Copy model to all roles?"
        slotFooter={
          <Flex justify="end" gap="density-xs" align="center" className="w-full">
            <Button kind="tertiary" color="neutral" onClick={() => setCopyConfirmOpen(false)}>
              Cancel
            </Button>
            <Button
              color="brand"
              onClick={() => {
                copyToAllRoles(copySourceRole);
                setCopyConfirmOpen(false);
              }}
            >
              Copy
            </Button>
          </Flex>
        }
      >
        <Text>
          {`Every other role will use the ${ROLE_LABELS[copySourceRole] ?? copySourceRole} model and parameters. The entity detector is not changed.`}
        </Text>
      </Modal>
    </Stack>
  );
};
