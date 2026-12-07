// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  buildCreateModelRequest,
  CREATE_MODEL_DEFAULT_VALUES,
  createModelFormSchema,
  type CreateModelFormOutput,
} from '@studio/components/CreateModelModal/schema';

const values = (overrides: Partial<CreateModelFormOutput>): CreateModelFormOutput => ({
  ...(CREATE_MODEL_DEFAULT_VALUES as CreateModelFormOutput),
  name: 'my-model',
  ...overrides,
});

describe('buildCreateModelRequest', () => {
  it('sends only the name when nothing else is filled in', () => {
    expect(buildCreateModelRequest(values({}))).toEqual({ name: 'my-model' });
  });

  it('sends the fileset reference when one is picked', () => {
    expect(buildCreateModelRequest(values({ filesetRef: 'default/weights' }))).toEqual({
      name: 'my-model',
      fileset: 'default/weights',
    });
  });

  it('trims text and nests the system prompt and metadata', () => {
    expect(
      buildCreateModelRequest(
        values({
          description: '  A model  ',
          systemPrompt: ' Be brief. ',
          displayName: ' My Model ',
          capabilities: ['tool_calling'],
          inputModalities: ['text', 'image'],
          contextLength: 4096,
          maxOutputTokens: '',
        })
      )
    ).toEqual({
      name: 'my-model',
      description: 'A model',
      prompt: { system_prompt: 'Be brief.' },
      metadata: {
        display_name: 'My Model',
        capabilities: ['tool_calling'],
        input_modalities: ['text', 'image'],
        context_length: 4096,
      },
    });
  });
});

describe('createModelFormSchema', () => {
  it('rejects zero, negative and fractional counts', () => {
    for (const contextLength of [0, -1, 1.5, 'abc']) {
      const result = createModelFormSchema.safeParse({
        ...CREATE_MODEL_DEFAULT_VALUES,
        name: 'my-model',
        contextLength,
      });
      expect(result.success).toBe(false);
    }
  });
});
