// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import {
  type DetailField,
  getAdapterSpecFields,
  getArchitectureFields,
  getModelFeatureFields,
  getModelProvenanceFields,
  getModelSpecFields,
} from '@studio/routes/ModelDetailRoute/DetailsTab/fields';

const model = {
  name: 'my-model',
  workspace: 'ws',
  spec: {
    base_num_parameters: 2_000_000_000,
    context_size: 32_768,
    precision: 'bfloat16',
    num_layers: 28,
    hidden_size: 2048,
    tied_embeddings: true,
  },
} as ModelEntity;

const valueOf = (fields: DetailField[], label: string) =>
  fields.find((field) => field.label === label)?.value;

describe('getModelSpecFields', () => {
  it('formats the size of the model', () => {
    const fields = getModelSpecFields(model);

    expect(valueOf(fields, 'Parameters')).toBe('2B');
    expect(valueOf(fields, 'Context Size')).toMatch(/ tokens$/);
    expect(valueOf(fields, 'Precision')).toBe('BFLOAT16');
  });

  it('leaves values unset without a spec', () => {
    expect(getModelSpecFields({ ...model, spec: undefined }).every((field) => !field.value)).toBe(
      true
    );
  });

  it('names the model type from its spec', () => {
    const typeOf = (spec: ModelEntity['spec']) =>
      valueOf(getModelSpecFields({ ...model, spec }), 'Model Type');

    expect(typeOf({ ...model.spec!, is_chat: true })).toBe('Chat');
    expect(typeOf({ ...model.spec!, head_type: 'cross_encoder' })).toBe('Reranker');
  });
});

describe('getModelFeatureFields', () => {
  it('only flags trusted remote code when it is on', () => {
    expect(valueOf(getModelFeatureFields(model), 'Trust Remote Code')).toBeUndefined();
    expect(
      valueOf(getModelFeatureFields({ ...model, trust_remote_code: true }), 'Trust Remote Code')
    ).toBe(true);
  });
});

describe('getModelProvenanceFields', () => {
  it('ignores an owner that is not a string', () => {
    const fields = getModelProvenanceFields({ ...model, ownership: { created_by: { id: 1 } } });

    expect(valueOf(fields, 'Created by')).toBeUndefined();
  });
});

describe('getAdapterSpecFields', () => {
  it('shows the type and LoRA settings', () => {
    const adapter = {
      name: 'a',
      finetuning_type: 'lora',
      lora_config: { rank: 16, alpha: 32 },
    } as Adapter;

    expect(getAdapterSpecFields(adapter).map((field) => [field.label, field.value])).toEqual([
      ['Type', 'LoRA'],
      ['LoRA Rank', 16],
      ['LoRA Alpha', 32],
      ['Enabled', undefined],
    ]);
  });
});

describe('getArchitectureFields', () => {
  it('lists the network shape', () => {
    expect(getArchitectureFields(model.spec!)).toContainEqual({
      label: 'Tied Embeddings',
      value: true,
    });
  });
});
