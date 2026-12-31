/*
 * SPDX-FileCopyrightText: Copyright (c) 2022-2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */

import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { KeyValueRowsEditor } from '@nemo/common/src/components/KeyValueRowsEditor';
import { withMinimumOneRow } from '@nemo/common/src/components/KeyValueRowsEditor/createKeyValueRow';
import { Accordion, Banner, Stack, Text } from '@nvidia/foundations-react-core';
import type { WizardFormValues } from '@studio/routes/NewDeploymentRoute/schema';
import type { FC } from 'react';
import { type Control, type FieldErrors, useController } from 'react-hook-form';

export type AdvancedSettingsAccordionProps = {
  control: Control<WizardFormValues>;
  errors: FieldErrors<WizardFormValues>;
  advancedAccordion: string | undefined;
  onAdvancedAccordionChange: (value: string | undefined) => void;
};

const EnvironmentVariablesField: FC<Pick<AdvancedSettingsAccordionProps, 'control'>> = ({
  control,
}) => {
  const {
    field: { value, onChange, disabled },
    formState: { errors },
  } = useController({ control, name: 'additionalEnvs' });

  const rowErrors = Array.isArray(errors.additionalEnvs) ? errors.additionalEnvs : [];
  const firstError = rowErrors.find((rowError) => rowError?.key?.message)?.key?.message;

  return (
    <Stack gap="density-lg">
      <KeyValueRowsEditor
        rows={value}
        onChange={(rows) => onChange(withMinimumOneRow(rows))}
        disabled={disabled}
        slotHeading={<Text kind="label/bold/md">Environment Variables</Text>}
        keyColumn={{ header: 'Name', getInputLabel: (position) => `Name ${position}` }}
        addLabel="Add Variable"
      />
      {firstError ? (
        <Banner
          kind="inline"
          status="warning"
          attributes={{ BannerIcon: { className: 'self-start' } }}
        >
          {firstError}
        </Banner>
      ) : null}
    </Stack>
  );
};

export const AdvancedSettingsAccordion: FC<AdvancedSettingsAccordionProps> = ({
  control,
  errors,
  advancedAccordion,
  onAdvancedAccordionChange,
}) => (
  <Accordion
    className="[&>div]:border-b-0"
    onValueChange={onAdvancedAccordionChange}
    items={[
      {
        value: 'advanced',
        chevronPosition: 'start',
        slotTrigger: `${advancedAccordion === 'advanced' ? 'Hide' : 'Show'} Advanced Settings`,
        slotContent: (
          <Stack gap="density-lg" className="pt-density-md">
            <ControlledTextInput
              useControllerProps={{ control, name: 'diskSize' }}
              name="diskSize"
              label={<Text kind="label/bold/md">Disk Size</Text>}
              placeholder="50Gi"
              className="w-[4.5rem] shrink-0"
              formFieldProps={{
                className: 'w-full',
                labelPosition: 'left',
                slotInfo: 'Size of the volume holding the model weights. Defaults to 50Gi.',
                slotError: errors.diskSize?.message,
                attributes: {
                  FormFieldContentGroup: {
                    className:
                      'w-full min-w-0 [&>:last-child]:flex [&>:last-child]:min-w-0 [&>:last-child]:flex-1 [&>:last-child]:justify-end',
                  },
                },
              }}
            />
            <EnvironmentVariablesField control={control} />
          </Stack>
        ),
      },
    ]}
  />
);
