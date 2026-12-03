// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useAgentsListAgentImages } from '@nemo/sdk/generated/agents/agents';
import type { AgentImage } from '@nemo/sdk/generated/agents/schema/AgentImage';
import { ImagesTab } from '@studio/routes/agents/AgentDetailRoute/ImagesTab';
import { render, screen } from '@testing-library/react';

vi.mock('@nemo/sdk/generated/agents/agents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/agents/agents')>()),
  useAgentsListAgentImages: vi.fn(),
}));

const image = (overrides: Partial<AgentImage>): AgentImage => ({
  id: 'sha256:a',
  tags: ['nemo-agents/ws/calc:1'],
  created: '2026-12-01T00:00:00Z',
  size_bytes: 2048,
  deployments: [],
  protected_by: [],
  ...overrides,
});

const mockImages = (
  data: AgentImage[] | undefined,
  state: Partial<{ isPending: boolean; isError: boolean }> = {}
) =>
  vi.mocked(useAgentsListAgentImages).mockReturnValue({
    data,
    isPending: false,
    isError: false,
    ...state,
  } as ReturnType<typeof useAgentsListAgentImages>);

describe('ImagesTab', () => {
  it('shows why each image is kept, or that the next cleanup removes it', () => {
    mockImages([
      image({ id: 'new', tags: ['nemo-agents/ws/calc:3'], protected_by: ['current'] }),
      image({
        id: 'deployed',
        tags: ['nemo-agents/ws/calc:2'],
        protected_by: ['referenced'],
        deployments: ['prod'],
      }),
      image({ id: 'old', tags: ['nemo-agents/ws/calc:1'] }),
    ]);

    render(<ImagesTab workspace="ws" agentName="calc" />);

    expect(screen.getByText('nemo-agents/ws/calc:3')).toBeInTheDocument();
    expect(screen.getByText('Newest build')).toBeInTheDocument();
    expect(screen.getByText('Used by prod')).toBeInTheDocument();
    expect(screen.getByText('Removed at next cleanup')).toBeInTheDocument();
  });

  it('explains an empty list', () => {
    mockImages([]);

    render(<ImagesTab workspace="ws" agentName="calc" />);

    expect(screen.getByText(/No images built on this platform/)).toBeInTheDocument();
  });

  it('reports a failed load', () => {
    mockImages(undefined, { isError: true });

    render(<ImagesTab workspace="ws" agentName="calc" />);

    expect(screen.getByText('Could not load images.')).toBeInTheDocument();
  });
});
