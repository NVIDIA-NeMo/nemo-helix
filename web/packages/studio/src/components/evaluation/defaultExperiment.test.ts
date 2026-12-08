// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createExperiment, getExperiment } from '@nemo/sdk/generated/platform/experiments';
import {
  DEFAULT_EXPERIMENT_AGENT_KEY,
  defaultExperimentName,
  ensureDefaultExperiment,
  isDefaultExperiment,
} from '@studio/components/evaluation/defaultExperiment';
import { AxiosError, AxiosHeaders } from 'axios';

vi.mock('@nemo/sdk/generated/platform/experiments', () => ({
  getExperiment: vi.fn(),
  createExperiment: vi.fn(),
}));

const httpError = (status: number) =>
  new AxiosError('failed', String(status), undefined, undefined, {
    status,
    statusText: '',
    data: {},
    headers: {},
    config: { headers: new AxiosHeaders() },
  });

const EXPERIMENT = {
  id: 'grp_1',
  name: 'my-agent-experiment',
  metadata: { [DEFAULT_EXPERIMENT_AGENT_KEY]: 'my-agent' },
} as never;
const ORDINARY = { id: 'grp_2', name: 'my-agent-experiment', metadata: {} } as never;

afterEach(() => {
  vi.clearAllMocks();
});

describe('ensureDefaultExperiment', () => {
  it('names the experiment after the bare agent name', () => {
    expect(defaultExperimentName('ws/my-agent')).toBe('my-agent-experiment');
  });

  it('returns the existing experiment without creating one', async () => {
    vi.mocked(getExperiment).mockResolvedValue(EXPERIMENT);

    await expect(ensureDefaultExperiment('ws', 'ws/my-agent')).resolves.toBe(EXPERIMENT);
    expect(createExperiment).not.toHaveBeenCalled();
  });

  it('creates the experiment, marked as the default, on first use', async () => {
    vi.mocked(getExperiment).mockRejectedValue(httpError(404));
    vi.mocked(createExperiment).mockResolvedValue(EXPERIMENT);

    await expect(ensureDefaultExperiment('ws', 'ws/my-agent')).resolves.toBe(EXPERIMENT);
    const [, request] = vi.mocked(createExperiment).mock.calls[0];
    expect(request).toMatchObject({
      name: 'my-agent-experiment',
      metadata: { [DEFAULT_EXPERIMENT_AGENT_KEY]: 'my-agent' },
    });
    expect(isDefaultExperiment(request)).toBe(true);
  });

  it('reads back the winner when a concurrent create got there first', async () => {
    vi.mocked(getExperiment)
      .mockRejectedValueOnce(httpError(404))
      .mockResolvedValueOnce(EXPERIMENT);
    vi.mocked(createExperiment).mockRejectedValue(httpError(409));

    await expect(ensureDefaultExperiment('ws', 'my-agent')).resolves.toBe(EXPERIMENT);
  });

  it('creates a distinct tagged default when the conventional name is an ordinary experiment', async () => {
    vi.mocked(getExperiment).mockResolvedValueOnce(ORDINARY).mockRejectedValueOnce(httpError(404));
    vi.mocked(createExperiment).mockResolvedValue(EXPERIMENT);

    await expect(ensureDefaultExperiment('ws', 'ws/my-agent')).resolves.toBe(EXPERIMENT);
    const [, request] = vi.mocked(createExperiment).mock.calls[0];
    expect(request).toMatchObject({ name: 'my-agent-experiment-default' });
  });

  it('surfaces other lookup failures instead of creating', async () => {
    vi.mocked(getExperiment).mockRejectedValue(httpError(500));

    await expect(ensureDefaultExperiment('ws', 'my-agent')).rejects.toThrow();
    expect(createExperiment).not.toHaveBeenCalled();
  });
});
