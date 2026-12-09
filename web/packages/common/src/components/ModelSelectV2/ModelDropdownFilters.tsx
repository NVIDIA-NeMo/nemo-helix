// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  toModelCapabilities,
  toModelModalities,
  toModelSizeBuckets,
  withoutContradictoryCapabilities,
  type ModelFilterControls,
  type ModelFilterOption,
} from '@nemo/common/src/api/models/modelFilters';
import {
  ModelFilterSelect,
  toItems,
} from '@nemo/common/src/components/ModelSelectV2/ModelFilterSelect';
import { Flex } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

const CAPABILITY_PREFIX = 'capability:';
const EXCLUDED_CAPABILITY_PREFIX = 'excluded-capability:';
const INPUT_PREFIX = 'input:';

const withPrefix = (prefix: string, options: ModelFilterOption[]): ModelFilterOption[] =>
  options.map((option) => ({ ...option, value: `${prefix}${option.value}` }));

const withoutPrefix = (prefix: string, values: readonly string[]): string[] =>
  values.filter((value) => value.startsWith(prefix)).map((value) => value.slice(prefix.length));

export const ModelDropdownFilters: FC<ModelFilterControls> = ({
  values,
  onChange,
  providerOptions,
  capabilityOptions,
  excludedCapabilityOptions,
  inputModalityOptions,
  sizeOptions,
  providersLoading,
}) => {
  const prefixedCapabilities = withPrefix(CAPABILITY_PREFIX, capabilityOptions);
  const prefixedExclusions = withPrefix(EXCLUDED_CAPABILITY_PREFIX, excludedCapabilityOptions);
  const prefixedFeatures = [...prefixedCapabilities, ...prefixedExclusions];
  const prefixedInputs = withPrefix(INPUT_PREFIX, inputModalityOptions);

  return (
    <Flex gap="density-sm" className="px-2 pb-2 w-full" data-testid="model-select-v2-filters">
      <ModelFilterSelect
        name="providers"
        label="Filter by provider"
        className="min-w-0 w-[30%] shrink-0"
        placeholder={providersLoading ? 'Loading...' : 'Provider'}
        values={values.providers}
        options={providerOptions}
        disabled={!values.providers?.length && providerOptions.length === 0}
        onChange={(providers) => onChange({ ...values, providers })}
      />
      <ModelFilterSelect
        name="sizes"
        label="Filter by size"
        className="min-w-0 w-[24%] shrink-0"
        placeholder="Size"
        values={values.sizes}
        options={sizeOptions}
        onChange={(next) => onChange({ ...values, sizes: toModelSizeBuckets(next) })}
      />
      <ModelFilterSelect
        name="capabilities"
        label="Filter by capability"
        className="min-w-0 flex-1"
        placeholder="Capabilities"
        listSelected
        values={[
          ...(values.capabilities ?? []).map((value) => `${CAPABILITY_PREFIX}${value}`),
          ...(values.excludedCapabilities ?? []).map(
            (value) => `${EXCLUDED_CAPABILITY_PREFIX}${value}`
          ),
          ...(values.inputModalities ?? []).map((value) => `${INPUT_PREFIX}${value}`),
        ]}
        options={[...prefixedFeatures, ...prefixedInputs]}
        items={[
          { kind: 'section', slotHeading: 'Features', items: toItems(prefixedFeatures) },
          { kind: 'section', slotHeading: 'Input', items: toItems(prefixedInputs) },
        ]}
        onChange={(next) =>
          onChange(
            withoutContradictoryCapabilities(values, {
              ...values,
              capabilities: toModelCapabilities(withoutPrefix(CAPABILITY_PREFIX, next)),
              excludedCapabilities: toModelCapabilities(
                withoutPrefix(EXCLUDED_CAPABILITY_PREFIX, next)
              ),
              inputModalities: toModelModalities(withoutPrefix(INPUT_PREFIX, next)),
            })
          )
        }
      />
    </Flex>
  );
};
