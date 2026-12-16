// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { orderExperimentsForModels } from '@studio/components/evaluation/ModelEvaluationWizard/experimentOrdering';

const experiment = (name: string, type?: ExperimentResponse['type']): ExperimentResponse => ({
  id: name,
  name,
  workspace: 'default',
  default_sort: '-created_at',
  type,
});

describe('orderExperimentsForModels', () => {
  it('lists model and untyped experiments first and agent experiments after, keeping each group in order', () => {
    const ordered = orderExperimentsForModels([
      experiment('agent-a', 'agent'),
      experiment('untyped-a'),
      experiment('model-a', 'model'),
      experiment('agent-b', 'agent'),
      experiment('untyped-b', null),
    ]);

    expect(ordered.map((e) => e.name)).toEqual([
      'untyped-a',
      'model-a',
      'untyped-b',
      'agent-a',
      'agent-b',
    ]);
  });

  it('never drops an experiment, since a type is a hint and not a rule', () => {
    const all = [experiment('a', 'agent'), experiment('b', 'model'), experiment('c')];
    expect(orderExperimentsForModels(all)).toHaveLength(all.length);
  });
});
