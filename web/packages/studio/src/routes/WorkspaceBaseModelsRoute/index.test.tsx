/*
 * SPDX-FileCopyrightText: Copyright (c) 2022-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */

import { getBaseModelsQueryKeyPrefix } from '@nemo/common/src/api/entity-store/useBaseModels';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { suppressConsoleError } from '@nemo/testing/utils/suppress-console';
import { ROUTES } from '@studio/constants/routes';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import React from 'react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router';

const mockNavigate = vi.fn();
const mockEnvironment = vi.hoisted(() => ({
  customizerEnabled: false,
  modelDetailsEnabled: false,
}));
const mockCatalog = vi.hoisted(() => ({ tab: 'all', filter: undefined as unknown }));

vi.mock('@studio/constants/environment', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@studio/constants/environment')>();
  return {
    ...actual,
    get CUSTOMIZER_ENABLED() {
      return mockEnvironment.customizerEnabled;
    },
    get MODEL_DETAILS_ENABLED() {
      return mockEnvironment.modelDetailsEnabled;
    },
  };
});

vi.mock('react-router', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...(actual as object),
    useNavigate: () => mockNavigate,
  };
});

const mockModel: ModelEntity = {
  id: 'model-id-1',
  name: 'my-model',
  workspace: 'ws1',
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
  spec: {},
} as ModelEntity;

vi.mock('@nemo/common/src/api/entity-store/useBaseModels', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/api/entity-store/useBaseModels')>()),
  useBaseModelsCount: () => undefined,
  useBaseModels: ({ filter }: { filter?: unknown }) => {
    mockCatalog.filter = filter;
    return {
      models: [mockModel],
      isLoading: false,
      isError: false,
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      refetch: vi.fn(),
    };
  },
}));

vi.mock('@nemo/sdk/generated/platform/models', () => ({
  useModelsGetModel: () => ({
    data: undefined,
    isLoading: false,
  }),
}));

vi.mock('@nemo/common/src/hooks/useStudioDataViewState', () => ({
  useStudioDataViewState: () => ({
    sorting: { state: [{ id: 'name', desc: false }], set: vi.fn() },
    searchBar: { state: '', set: vi.fn() },
    columnFiltering: { state: [], set: vi.fn() },
    pagination: { state: { pageIndex: 0, pageSize: 50 } },
    rowSelection: { state: {}, set: vi.fn() },
    tab: { state: mockCatalog.tab, set: vi.fn() },
    resetFilters: vi.fn(),
    resetPagination: vi.fn(),
    apiFilter: {},
  }),
}));

vi.mock('@nemo/common/src/components/DataView/StudioDataView', () => ({
  StudioDataView: ({
    children,
    toolbarSlotEnd,
    tabs,
  }: {
    children: React.ReactNode;
    toolbarSlotEnd?: React.ReactNode;
    tabs?: Array<{ value: string; label: React.ReactNode }>;
  }) => (
    <div>
      {tabs?.map(({ value, label }) => (
        <button key={value} type="button" role="tab">
          {label}
        </button>
      ))}
      {toolbarSlotEnd}
      {children}
    </div>
  ),
}));

// DataView.CustomContent renders its children function with mock row data.
// `mockRows` is a module-level mutable so individual tests can inject multiple
// rows to exercise per-row prop discrimination.
let mockRows: Array<{ original: ModelEntity }> = [{ original: mockModel }];
vi.mock('@nemo/common/src/components/DataView/internal', () => ({
  CustomContent: ({
    children,
  }: {
    children: (props: { rows: Array<{ original: ModelEntity }> }) => React.ReactNode;
  }) => <>{children({ rows: mockRows })}</>,
}));

vi.mock('@studio/components/VirtualizedCardGrid', () => ({
  VirtualizedCardGrid: <T,>({
    items,
    renderCard,
  }: {
    items: T[];
    renderCard: (item: T) => React.ReactNode;
  }) => (
    <>
      {items.map((item, i) => (
        <div key={i}>{renderCard(item)}</div>
      ))}
    </>
  ),
}));

vi.mock('@studio/components/BaseModelCard', () => ({
  BaseModelCard: ({
    model,
    isChatAvailable,
    onClick,
  }: {
    model: ModelEntity;
    isChatAvailable?: boolean;
    onClick?: () => void;
  }) => (
    <button
      type="button"
      data-testid="base-model-card"
      data-model-id={model.id ?? ''}
      data-is-chat-available={String(isChatAvailable ?? false)}
      onClick={onClick}
    >
      {model.name}
    </button>
  ),
}));

vi.mock('@studio/providers/breadcrumbs/useBreadcrumbs', () => ({
  useBreadcrumbs: () => {},
}));

// Mock ModelPanel to capture props via data attributes for assertion
vi.mock('@studio/components/sidePanels/ModelPanels/ModelPanel', () => ({
  ModelPanel: ({
    open,
    defaultTab,
    model,
    overviewProps,
    onTabChange,
    onOpenChange,
    onModelDeleted,
  }: {
    open?: boolean;
    defaultTab?: string;
    model?: ModelEntity;
    overviewProps?: {
      slotActions?: React.ReactNode;
    };
    onTabChange?: (tab: string) => void;
    onOpenChange?: (open: boolean) => void;
    onModelDeleted?: () => void;
  }) => (
    <div
      data-testid="model-panel"
      data-open={String(open)}
      data-default-tab={defaultTab ?? ''}
      data-model-name={model?.name ?? ''}
    >
      {open && (
        <>
          {overviewProps?.slotActions}
          <button type="button" onClick={() => onOpenChange?.(false)}>
            Close panel
          </button>
          <button type="button" onClick={() => onTabChange?.(ModelDetailTab.Chat)}>
            Open chat tab
          </button>
          <button type="button" onClick={() => onModelDeleted?.()}>
            Delete model
          </button>
        </>
      )}
    </div>
  ),
}));

const actualRouter = await vi.importActual<typeof import('react-router')>('react-router');

const BrowserBackButton = () => {
  const navigate = actualRouter.useNavigate();
  return (
    <button type="button" onClick={() => navigate(-1)}>
      Browser back
    </button>
  );
};

const LocationProbe = () => {
  const location = useLocation();
  return <div data-testid="location">{`${location.pathname}${location.search}`}</div>;
};

const TestWrapper = ({
  initialEntry,
  children,
}: {
  initialEntry: string | string[];
  children: React.ReactNode;
}) => {
  const initialEntries = Array.isArray(initialEntry) ? initialEntry : [initialEntry];
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={initialEntries} initialIndex={initialEntries.length - 1}>
        <Routes>
          <Route element={children}>
            <Route path={ROUTES.workspace.baseModels} element={null} />
            <Route path={ROUTES.workspace.baseModelsModel} element={null} />
          </Route>
        </Routes>
        <LocationProbe />
        <BrowserBackButton />
      </MemoryRouter>
    </QueryClientProvider>
  );
};

describe('WorkspaceBaseModelsRoute deep linking', () => {
  // Import once to avoid per-test cold-start overhead that can exceed the test timeout
  // in the monorepo parallel test environment.
  let WorkspaceBaseModelsRoute: React.FC;
  beforeAll(async () => {
    ({ WorkspaceBaseModelsRoute } = await import('@studio/routes/WorkspaceBaseModelsRoute/index'));
  }, 30000);

  beforeEach(() => {
    vi.clearAllMocks();
    mockEnvironment.customizerEnabled = false;
    suppressConsoleError('was not wrapped in act');
  });

  it('opens model panel with model from path and passes defaultTab from the tab path segment', async () => {
    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models/my-model/chat">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    const panel = screen.getByTestId('model-panel');

    await waitFor(() => {
      expect(panel).toHaveAttribute('data-open', 'true');
    });
    expect(panel).toHaveAttribute('data-model-name', 'my-model');
    expect(panel).toHaveAttribute('data-default-tab', ModelDetailTab.Chat);
  });

  it("refreshes the deleted model's workspace lists and counts after a delete", async () => {
    const invalidateQueries = vi.spyOn(QueryClient.prototype, 'invalidateQueries');

    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models/my-model/details">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Delete model' }));

    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: getBaseModelsQueryKeyPrefix('ws1'),
    });
    invalidateQueries.mockRestore();
  });

  it('opens model panel with the details tab when the tab segment is details', async () => {
    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models/my-model/details">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );
    const panel = screen.getByTestId('model-panel');

    await waitFor(() => {
      expect(panel).toHaveAttribute('data-open', 'true');
    });
    expect(panel).toHaveAttribute('data-model-name', 'my-model');
    expect(panel).toHaveAttribute('data-default-tab', ModelDetailTab.Details);
  });

  it('redirects a model path without a tab segment to /details', async () => {
    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models/my-model">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent(
        '/workspaces/ws1/base-models/my-model/details'
      );
    });
    const panel = screen.getByTestId('model-panel');
    expect(panel).toHaveAttribute('data-open', 'true');
    expect(panel).toHaveAttribute('data-default-tab', ModelDetailTab.Details);
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it('redirects an unknown tab segment to /details and keeps list query params', async () => {
    const listQueryParams = new URLSearchParams({ s: 'llama' }).toString();

    render(
      <TestWrapper initialEntry={`/workspaces/ws1/base-models/my-model/unknown?${listQueryParams}`}>
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent(
        `/workspaces/ws1/base-models/my-model/details?${listQueryParams}`
      );
    });
    expect(screen.getByTestId('model-panel')).toHaveAttribute(
      'data-default-tab',
      ModelDetailTab.Details
    );
  });

  it.each(['details', 'chat'])('does not redirect when the tab segment is %s', async (tab) => {
    render(
      <TestWrapper initialEntry={`/workspaces/ws1/base-models/my-model/${tab}`}>
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    await waitFor(() => {
      expect(screen.getByTestId('model-panel')).toHaveAttribute('data-open', 'true');
    });
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it('does not render the dead evaluate action in the base model drawer', async () => {
    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models/my-model">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    await waitFor(() => {
      expect(screen.getByTestId('model-panel')).toHaveAttribute('data-open', 'true');
    });
    expect(screen.queryByRole('button', { name: 'Evaluate this Model' })).not.toBeInTheDocument();
  });

  it('does not open model panel when path has no model segment (list view)', async () => {
    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );
    const panel = screen.getByTestId('model-panel');

    await waitFor(() => {
      expect(panel).toHaveAttribute('data-open', 'false');
    });
    expect(panel).toHaveAttribute('data-model-name', '');
  });

  it('pushes the model panel path and keeps list query params when opening from the list', async () => {
    const queryParams = new URLSearchParams({
      s: 'llama',
      tab: 'fine-tunable',
      sort: '-created_at',
      page: '2',
    }).toString();

    render(
      <TestWrapper initialEntry={`/workspaces/ws1/base-models?${queryParams}`}>
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    fireEvent.click(await screen.findByTestId('base-model-card'));

    expect(mockNavigate).toHaveBeenCalledWith(
      `/workspaces/ws1/base-models/my-model/details?${queryParams}`
    );
  });

  it('opens the model detail page instead of the panel when model details are on', async () => {
    mockEnvironment.modelDetailsEnabled = true;
    try {
      render(
        <TestWrapper initialEntry="/workspaces/ws1/base-models?s=llama">
          <WorkspaceBaseModelsRoute />
        </TestWrapper>
      );

      fireEvent.click(await screen.findByTestId('base-model-card'));

      expect(mockNavigate).toHaveBeenCalledWith('/workspaces/ws1/base-models/my-model');
    } finally {
      mockEnvironment.modelDetailsEnabled = false;
    }
  });

  it('pushes the list path and keeps list query params when closing a model panel', async () => {
    const listQueryParams = new URLSearchParams({
      s: 'llama',
      tab: 'fine-tunable',
      sort: '-created_at',
    }).toString();

    render(
      <TestWrapper initialEntry={`/workspaces/ws1/base-models/my-model/chat?${listQueryParams}`}>
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    await waitFor(() => {
      expect(screen.getByTestId('model-panel')).toHaveAttribute('data-open', 'true');
    });
    fireEvent.click(screen.getByRole('button', { name: 'Close panel' }));

    expect(mockNavigate).toHaveBeenCalledWith(`/workspaces/ws1/base-models?${listQueryParams}`);
  });

  it('closes the panel when Back returns to the list', async () => {
    render(
      <TestWrapper
        initialEntry={[
          '/workspaces/ws1/base-models?s=llama',
          '/workspaces/ws1/base-models/my-model/details?s=llama',
        ]}
      >
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    await waitFor(() => {
      expect(screen.getByTestId('model-panel')).toHaveAttribute('data-open', 'true');
    });
    fireEvent.click(screen.getByRole('button', { name: 'Browser back' }));

    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent(
        '/workspaces/ws1/base-models?s=llama'
      );
    });
    expect(screen.getByTestId('model-panel')).toHaveAttribute('data-open', 'false');
  });

  it('pushes the selected panel tab to the path and keeps list query params', async () => {
    const listQueryParams = new URLSearchParams({ s: 'llama' }).toString();

    render(
      <TestWrapper initialEntry={`/workspaces/ws1/base-models/my-model/details?${listQueryParams}`}>
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    await waitFor(() => {
      expect(screen.getByTestId('model-panel')).toHaveAttribute('data-open', 'true');
    });
    fireEvent.click(screen.getByRole('button', { name: 'Open chat tab' }));

    expect(mockNavigate).toHaveBeenCalledWith(
      `/workspaces/ws1/base-models/my-model/chat?${listQueryParams}`
    );
  });
});

describe('WorkspaceBaseModelsRoute Fine-tunable tab', () => {
  let WorkspaceBaseModelsRoute: React.FC;
  beforeAll(async () => {
    ({ WorkspaceBaseModelsRoute } = await import('@studio/routes/WorkspaceBaseModelsRoute/index'));
  }, 30000);

  beforeEach(() => {
    vi.clearAllMocks();
    mockEnvironment.customizerEnabled = false;
    suppressConsoleError('was not wrapped in act');
  });

  afterEach(() => {
    mockCatalog.tab = 'all';
  });

  it('hides the tabs when customizer is disabled', () => {
    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    expect(screen.queryByRole('tab', { name: 'Fine-tunable' })).not.toBeInTheDocument();
  });

  it('shows All and Fine-tunable tabs when customizer is enabled', async () => {
    mockEnvironment.customizerEnabled = true;

    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    expect(await screen.findByRole('tab', { name: 'All' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Fine-tunable' })).toBeInTheDocument();
  });

  it('lists only fine-tunable models on the Fine-tunable tab', async () => {
    mockEnvironment.customizerEnabled = true;
    mockCatalog.tab = 'fine-tunable';

    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    await screen.findByRole('tab', { name: 'Fine-tunable' });
    expect(mockCatalog.filter).toEqual({ fileset: true });
  });

  it('ignores the Fine-tunable tab when customizer is disabled', () => {
    mockCatalog.tab = 'fine-tunable';

    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    expect(mockCatalog.filter).toBeUndefined();
  });
});

describe('WorkspaceBaseModelsRoute card prop wiring', () => {
  let WorkspaceBaseModelsRoute: React.FC;
  beforeAll(async () => {
    ({ WorkspaceBaseModelsRoute } = await import('@studio/routes/WorkspaceBaseModelsRoute/index'));
  }, 30000);

  beforeEach(() => {
    vi.clearAllMocks();
    mockEnvironment.customizerEnabled = false;
    mockRows = [{ original: mockModel }];
    suppressConsoleError('was not wrapped in act');
  });

  it('forwards isChatAvailable derived from getModelEntityChatStatus per row', async () => {
    // `mockModel` has no `api_endpoint`, no `base_model`, and a `created_at` of
    // 2024-01-01 — well outside the 5-minute creation grace window — so
    // `getModelEntityChatStatus` returns 'enabled' via the optimistic standalone path.
    const chatModel = { ...mockModel, id: 'chat-id', name: 'chat-model' } as ModelEntity;
    // Inside the grace period → 'pending' (not 'enabled') so isChatAvailable=false.
    const recentModel = {
      ...mockModel,
      id: 'recent-id',
      name: 'recent-model',
      created_at: new Date().toISOString(),
    } as ModelEntity;
    mockRows = [{ original: chatModel }, { original: recentModel }];

    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    const cards = await screen.findAllByTestId('base-model-card');
    const byId = new Map(cards.map((c) => [c.getAttribute('data-model-id'), c]));
    expect(byId.get('chat-id')).toHaveAttribute('data-is-chat-available', 'true');
    expect(byId.get('recent-id')).toHaveAttribute('data-is-chat-available', 'false');
  });
});

describe('WorkspaceBaseModelsRoute header', () => {
  let WorkspaceBaseModelsRoute: React.FC;
  beforeAll(async () => {
    ({ WorkspaceBaseModelsRoute } = await import('@studio/routes/WorkspaceBaseModelsRoute/index'));
  }, 30000);

  it('offers a Create Model action', () => {
    render(
      <TestWrapper initialEntry="/workspaces/ws1/base-models">
        <WorkspaceBaseModelsRoute />
      </TestWrapper>
    );

    expect(screen.getByRole('button', { name: 'Create Model' })).toBeInTheDocument();
  });
});
