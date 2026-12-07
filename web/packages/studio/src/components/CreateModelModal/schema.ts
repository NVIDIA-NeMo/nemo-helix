// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { sanitizeEntityName, toValidEntityName } from '@nemo/common/src/utils/entityName';
import type { CreateModelEntityRequest, ModelMetadata } from '@nemo/sdk/generated/platform/schema';
import { ModelCapability } from '@nemo/sdk/generated/platform/schema/ModelCapability';
import { ModelModality } from '@nemo/sdk/generated/platform/schema/ModelModality';
import { z } from 'zod';

const optionalCount = z.union([z.number().int().min(1), z.literal('')], {
  errorMap: () => ({ message: 'Enter a whole number, 1 or more' }),
});

export const createModelFormSchema = z.object({
  name: z
    .string()
    .refine((value) => sanitizeEntityName(value) !== undefined, {
      message: 'Name must start with a letter and be at least 2 characters.',
    })
    .transform((value) => toValidEntityName(value, value)),
  description: z.string().max(1000, 'Description must be 1000 characters or fewer'),
  filesetRef: z.string().nullable(),
  systemPrompt: z.string(),
  displayName: z.string().max(255, 'Display name must be 255 characters or fewer'),
  capabilities: z.array(z.nativeEnum(ModelCapability)),
  inputModalities: z.array(z.nativeEnum(ModelModality)),
  outputModalities: z.array(z.nativeEnum(ModelModality)),
  contextLength: optionalCount,
  maxOutputTokens: optionalCount,
});

export type CreateModelFormInput = z.input<typeof createModelFormSchema>;
export type CreateModelFormOutput = z.output<typeof createModelFormSchema>;

export const CREATE_MODEL_DEFAULT_VALUES: CreateModelFormInput = {
  name: '',
  description: '',
  filesetRef: null,
  systemPrompt: '',
  displayName: '',
  capabilities: [],
  inputModalities: [],
  outputModalities: [],
  contextLength: '',
  maxOutputTokens: '',
};

/** Hand-set metadata, or undefined when nothing was filled in. `sources` stays empty, so the
 *  metadata controller never overwrites these values. */
function buildMetadata(values: CreateModelFormOutput): ModelMetadata | undefined {
  const metadata: ModelMetadata = {
    ...(values.displayName.trim() && { display_name: values.displayName.trim() }),
    ...(values.capabilities.length > 0 && { capabilities: values.capabilities }),
    ...(values.inputModalities.length > 0 && { input_modalities: values.inputModalities }),
    ...(values.outputModalities.length > 0 && { output_modalities: values.outputModalities }),
    ...(typeof values.contextLength === 'number' && { context_length: values.contextLength }),
    ...(typeof values.maxOutputTokens === 'number' && {
      max_output_tokens: values.maxOutputTokens,
    }),
  };
  return Object.keys(metadata).length > 0 ? metadata : undefined;
}

export function buildCreateModelRequest(values: CreateModelFormOutput): CreateModelEntityRequest {
  const metadata = buildMetadata(values);
  return {
    name: values.name,
    ...(values.description.trim() && { description: values.description.trim() }),
    ...(values.filesetRef && { fileset: values.filesetRef }),
    ...(values.systemPrompt.trim() && { prompt: { system_prompt: values.systemPrompt.trim() } }),
    ...(metadata && { metadata }),
  };
}
