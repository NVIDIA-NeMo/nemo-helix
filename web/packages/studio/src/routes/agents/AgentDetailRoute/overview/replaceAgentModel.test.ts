// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { replaceAgentModel } from '@studio/routes/agents/AgentDetailRoute/overview/replaceAgentModel';

describe('replaceAgentModel', () => {
  it('patches every entry that uses the model and leaves the others out', () => {
    const config = {
      models: { default: { provider: 'openai', model: 'a' }, judge: { model: 'b' } },
      harnesses: { hermes: { kind: 'hermes', model: { model: 'a' } }, codex: { kind: 'codex' } },
    };

    expect(replaceAgentModel(config, 'a', 'c')).toEqual({
      models: { default: { model: 'c' } },
      harnesses: { hermes: { model: { model: 'c' } } },
    });
  });

  it('patches NAT workflow models', () => {
    const config = { llms: { main: { _type: 'openai', model_name: 'a' } } };

    expect(replaceAgentModel(config, 'a', 'c')).toEqual({ llms: { main: { model_name: 'c' } } });
  });
});
