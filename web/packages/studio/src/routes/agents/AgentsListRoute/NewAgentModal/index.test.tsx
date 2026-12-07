// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Button } from '@nvidia/foundations-react-core';
import { AGENT_SOURCE_LABEL_KEY, AgentSource } from '@studio/api/agents/agentSource';
import { getBuildThenDeployRequest } from '@studio/api/agents/buildThenDeploy';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { LINK_GITHUB_NEW_FINE_GRAINED_TOKEN } from '@studio/constants/links';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { server } from '@studio/mocks/node';
import { NewAgentModal } from '@studio/routes/agents/AgentsListRoute/NewAgentModal';
import {
  AGENT_CONFIG_PATTERNS,
  MAX_DISCOVERED_CONFIG_READS,
  MAX_PICKED_FILES,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import { sshHostOf } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/git';
import { agentSpecFilesetName } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { getAgentsListRoute } from '@studio/routes/utils';
import { mockExecutionProfiles } from '@studio/tests/util/mockAgentDeploymentCapabilities';
import { mockFeatureFlags } from '@studio/tests/util/mockFeatureFlags';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { fireEvent, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';
import { useLocation } from 'react-router';

beforeEach(() => {
  mockFeatureFlags({ gitAgentsEnabled: true });
});

const workspace = workspace1.workspace;
const FILESETS_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets`;
const FILESET_URL = `${FILESETS_URL}/:name`;
const UPLOAD_URL = `${FILESET_URL}/-/*`;
const AGENTS_URL = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/agents`;
const AGENT_URL = `${AGENTS_URL}/:name`;
const DEPLOYMENTS_URL = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/deployments`;
const HOST_KEY_LINE = 'gitlab.example.com ssh-ed25519 AAAA';
const FIND_FILES_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/git-repositories/find-files`;
const SECRETS_URL = `${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/:workspace/secrets`;
const DEPLOYMENT_MODES_URL = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/deployment-modes`;
const VIRTUAL_MODEL_URL = `${PLATFORM_BASE_URL}/apis/inference-gateway/v2/workspaces/:workspace/virtual-models/:name`;
const MODEL_URL = `${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/models/:name`;
const PROVIDER_URL = `${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/providers/:name`;

const FABRIC_YAML = `config_format: nemo-agents-spec-v1
name: calc
description: Adds numbers
`;

const DEFAULT_MODEL_YAML = `${FABRIC_YAML}models:
  default:
    provider: nvidia
    model: \${NEMO_DEFAULT_MODEL}
`;

const platformEnv = vi.hoisted(() => ({ defaultModel: '' }));

vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  get DEFAULT_MODEL() {
    return platformEnv.defaultModel;
  },
}));

vi.mock('@nemo/common/src/components/ModelSelectV2/WorkspaceModelSelect', () => ({
  WorkspaceModelSelect: ({
    value,
    onValueChange,
    ...props
  }: {
    value: { model: string } | null;
    onValueChange: (next: { model: string }) => void;
    'aria-label': string;
  }) => (
    <input
      aria-label={props['aria-label']}
      value={value?.model ?? ''}
      onChange={(event) => onValueChange({ model: event.target.value })}
    />
  ),
}));

const makeFile = (relativePath: string, contents: string): File => {
  const file = new File([contents], relativePath.split('/').pop() ?? relativePath, {
    type: 'text/plain',
  });
  Object.defineProperty(file, 'webkitRelativePath', { value: relativePath });
  return file;
};

/** Blocks its reads until released, so selections can resolve out of order. */
const deferredFile = (relativePath: string, contents: string) => {
  const file = makeFile(relativePath, contents);
  const bytes = new TextEncoder().encode(contents);
  let release = () => {};
  let read = false;
  const open = new Promise<void>((resolve) => {
    release = resolve;
  });

  Object.defineProperty(file, 'arrayBuffer', {
    value: async () => {
      await open;
      read = true;
      return bytes.buffer;
    },
  });
  Object.defineProperty(file, 'text', {
    value: async () => {
      await open;
      read = true;
      return contents;
    },
  });

  return { file, release: () => release(), read: () => read };
};

const DEFAULT_FILES = [
  makeFile('calc-agent/agent.yaml', FABRIC_YAML),
  makeFile('calc-agent/mcps/calculator.py', 'print(1)\n'),
];

type RepositoryFile = string | { status: number; detail: string };

interface Scenario {
  filesetExists?: boolean;
  agentExists?: boolean;
  /** `workspace/name` models with no VirtualModel; every other model exists. */
  missingModels?: string[];
  /** Status of the provider serving every model. */
  providerStatus?: string;
  /** The files of the GitHub repository a lookup or a repository-backed fileset reads, by repository path. */
  repository?: Record<string, RepositoryFile>;
}

const directoryOf = (path: string): string =>
  path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '';

/** Answers find-files the way the files service does for the lookup Studio sends. */
const findFilesResponse = (repository: Record<string, RepositoryFile>, root: string) => {
  const prefix = root ? `${root}/` : '';
  const yaml = Object.keys(repository)
    .filter((path) => path.startsWith(prefix))
    .map((path) => path.slice(prefix.length))
    .filter(
      (path) =>
        /\.ya?ml$/i.test(path) &&
        !path.split('/').some((segment) => segment.startsWith('.') || segment === 'node_modules')
    );
  const paths = yaml.filter(
    (path) =>
      path.split('/').pop() === 'agent.yaml' ||
      !yaml.includes([directoryOf(path), 'agent.yaml'].filter(Boolean).join('/'))
  );
  const contents = Object.fromEntries(
    paths.flatMap((path) => {
      const file = repository[`${prefix}${path}`];
      return typeof file === 'string' ? [[path, file]] : [];
    })
  );
  return { revision: 'a'.repeat(40), paths, contents };
};

const mockHelix = ({
  filesetExists = false,
  agentExists = false,
  missingModels = [],
  providerStatus = 'READY',
  repository = { 'agent.yaml': FABRIC_YAML },
}: Scenario = {}) => {
  const uploaded: string[] = [];
  const created: {
    name?: string;
    config?: { models?: { default?: { model?: string } } };
    labels?: Record<string, string>;
  }[] = [];
  const filesets: { storage?: unknown }[] = [];
  const deleted: string[] = [];
  const deployments: { agent?: string; deployment_mode?: string }[] = [];
  const providerLookups: string[] = [];
  const lookups: { storage: { path?: string; token_secret?: string } }[] = [];
  const downloads: string[] = [];
  const filesetRoot = () => {
    const path = (filesets.at(-1)?.storage as { path?: string } | undefined)?.path;
    return path ? `${path}/` : '';
  };

  server.use(
    http.post(FIND_FILES_URL, async ({ request }) => {
      const body = (await request.json()) as (typeof lookups)[number];
      lookups.push(body);
      return HttpResponse.json(findFilesResponse(repository, body.storage.path ?? ''));
    }),
    http.get(UPLOAD_URL, ({ request }) => {
      const path = `${filesetRoot()}${decodeURIComponent(new URL(request.url).pathname.split('/-/')[1] ?? '')}`;
      downloads.push(path);
      const file = repository[path];
      if (file === undefined) {
        return HttpResponse.json({ detail: 'not found' }, { status: 404 });
      }
      if (typeof file !== 'string') {
        return HttpResponse.json({ detail: file.detail }, { status: file.status });
      }
      return HttpResponse.text(file);
    }),
    http.get(FILESET_URL, ({ params }) =>
      filesetExists
        ? HttpResponse.json({ name: params['name'], workspace })
        : HttpResponse.json({ detail: 'not found' }, { status: 404 })
    ),
    http.get(AGENT_URL, ({ params }) =>
      agentExists
        ? HttpResponse.json({ name: params['name'], workspace })
        : HttpResponse.json({ detail: 'not found' }, { status: 404 })
    ),
    http.delete(FILESET_URL, ({ params }) => {
      deleted.push(String(params['name']));
      return HttpResponse.json({ name: 'deleted' });
    }),
    http.post(FILESETS_URL, async ({ request }) => {
      const body = (await request.json()) as { storage?: unknown };
      filesets.push(body);
      return HttpResponse.json(body);
    }),
    http.put(UPLOAD_URL, ({ request }) => {
      uploaded.push(decodeURIComponent(new URL(request.url).pathname.split('/-/')[1] ?? ''));
      return HttpResponse.json({ path: 'ok' });
    }),
    http.post(AGENTS_URL, async ({ request }) => {
      const body = (await request.json()) as (typeof created)[number];
      created.push(body);
      return HttpResponse.json({ ...body, workspace }, { status: 201 });
    }),
    http.post(DEPLOYMENTS_URL, async ({ request }) => {
      const body = (await request.json()) as { agent?: string; deployment_mode?: string };
      deployments.push(body);
      return HttpResponse.json({ ...body, name: `${body.agent}-dep`, workspace }, { status: 201 });
    }),
    http.get(VIRTUAL_MODEL_URL, ({ params }) => {
      const ref = `${params['workspace']}/${params['name']}`;
      return missingModels.includes(ref)
        ? HttpResponse.json({ detail: 'not found' }, { status: 404 })
        : HttpResponse.json({ ...params, default_model_entity: ref });
    }),
    http.get(MODEL_URL, ({ params }) =>
      HttpResponse.json({ ...params, model_providers: [`${params['workspace']}/build`] })
    ),
    http.get(PROVIDER_URL, ({ params }) => {
      providerLookups.push(`${params['workspace']}/${params['name']}`);
      return HttpResponse.json({ ...params, status: providerStatus, status_message: 'bad key' });
    })
  );

  return { uploaded, created, filesets, deleted, deployments, providerLookups, lookups, downloads };
};

const AgentDetailStub = () => {
  const request = getBuildThenDeployRequest(useLocation().state);
  return (
    <>
      <div>Agent detail page</div>
      {request ? <div>{`Build then deploy with ${request.mode}`}</div> : null}
    </>
  );
};

const renderModal = () =>
  renderRoute(undefined, {
    history: getAgentsListRoute(workspace),
    routes: [
      {
        path: ROUTES.workspace.agentsList,
        element: <NewAgentModal open onClose={vi.fn()} workspace={workspace} />,
      },
      { path: ROUTES.workspace.agentDetail, element: <AgentDetailStub /> },
    ],
  });

const openUploadTab = async (dialog: HTMLElement) => {
  fireEvent.click(within(dialog).getByRole('tab', { name: 'Register with code upload' }));
  await screen.findByTestId('agent-directory-input');
};

const openPromptTab = (dialog: HTMLElement) => {
  fireEvent.click(within(dialog).getByRole('tab', { name: 'Coding agent prompt' }));
};

const openGitTab = async (dialog: HTMLElement) => {
  fireEvent.click(within(dialog).getByRole('tab', { name: 'Register from Git' }));
  await within(dialog).findByRole('textbox', { name: 'Repository URL' });
};

const pickDirectory = (dialog: HTMLElement, files: File[] = DEFAULT_FILES) => {
  fireEvent.change(within(dialog).getByTestId('agent-directory-input'), { target: { files } });
};

/** Individually picked files carry no relative path, the way a file picker reports them. */
const pickFiles = (dialog: HTMLElement, files: File[]) => {
  fireEvent.change(within(dialog).getByTestId('agent-files-input'), { target: { files } });
};

const looseFile = (name: string, contents: string): File =>
  new File([contents], name, { type: 'text/plain' });

const submit = async (dialog: HTMLElement, user: ReturnType<typeof userEvent.setup>) => {
  await user.click(
    within(dialog).getByRole('button', { name: /^(Register|Replace and register)$/ })
  );
};

describe('NewAgentModal coding agent prompt tab', () => {
  it('copies the integration prompt, left open for the name nothing has assigned yet', async () => {
    // `userEvent.setup()` stubs `navigator.clipboard`, so the prompt is readable back from it.
    const user = userEvent.setup();
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    openPromptTab(dialog);
    await user.click(await within(dialog).findByRole('button', { name: 'Copy code' }));

    const prompt = await navigator.clipboard.readText();
    expect(prompt).toContain('nemo-agent-config');
    expect(prompt).toContain(workspace);
    // The list page creates nothing up front, so the prompt has to ask for the agent name.
    expect(prompt).toContain('<agent-name>');
  });

  it('offers Close rather than Create, since the prompt has nothing to submit', async () => {
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    openPromptTab(dialog);

    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Close' })).toBeInTheDocument()
    );
    expect(within(dialog).queryByRole('button', { name: 'Register' })).not.toBeInTheDocument();
  });

  it('leaves an upload failure behind when the user switches back to the prompt', async () => {
    const user = userEvent.setup();
    mockHelix({ filesetExists: true, agentExists: true });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());
    await submit(dialog, user);
    expect(await within(dialog).findByText(/already owns the fileset/)).toBeInTheDocument();

    await user.click(within(dialog).getByRole('tab', { name: 'Coding agent prompt' }));

    await waitFor(() =>
      expect(within(dialog).queryByText(/already owns the fileset/)).not.toBeInTheDocument()
    );
  });
});

describe('NewAgentModal upload tab', () => {
  it('opens on upload, the primary way to create an agent', async () => {
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');

    expect(within(dialog).getByRole('tab', { name: 'Register with code upload' })).toHaveAttribute(
      'aria-selected',
      'true'
    );
    expect(await within(dialog).findByTestId('agent-directory-input')).toBeInTheDocument();
  });

  it('uploads the picked directory, then creates the agent', async () => {
    const user = userEvent.setup();
    const { uploaded, created } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());

    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect([...uploaded].sort()).toEqual(['agent.yaml', 'mcps/calculator.py']);
    expect(created[0]?.name).toBe('calc');
  });

  it('asks for a model when agent.yaml defers to the default one, and registers with it', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [makeFile('calc-agent/agent.yaml', DEFAULT_MODEL_YAML)]);
    const modelInput = await within(dialog).findByLabelText('Model');

    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    fireEvent.change(modelInput, { target: { value: `${workspace}/my-model` } });
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0]?.config?.models?.default?.model).toBe(`${workspace}/my-model`);
  });

  it('does not ask for a model when agent.yaml names one', async () => {
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());

    expect(within(dialog).queryByLabelText('Model')).not.toBeInTheDocument();
  });

  it('uploads individually picked files, with no directory to hold them', async () => {
    const user = userEvent.setup();
    const { uploaded, created } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickFiles(dialog, [
      looseFile('agent.yaml', FABRIC_YAML),
      looseFile('calculator.py', 'print(1)\n'),
    ]);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());

    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect([...uploaded].sort()).toEqual(['agent.yaml', 'calculator.py']);
  });

  it('uploads agent.yaml on its own', async () => {
    const user = userEvent.setup();
    const { uploaded, created } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickFiles(dialog, [looseFile('agent.yaml', FABRIC_YAML)]);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());
    expect(within(dialog).getByText(/^1 file,/)).toBeInTheDocument();

    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(uploaded).toEqual(['agent.yaml']);
  });

  it('uploads a config file with any name under that name', async () => {
    const user = userEvent.setup();
    const { uploaded, created } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickFiles(dialog, [looseFile('agent-mini-swe-agent.yaml', FABRIC_YAML)]);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());

    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(uploaded).toEqual(['agent-mini-swe-agent.yaml']);
  });

  it('shows why an owned name is refused instead of a generic failure', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix({ filesetExists: true, agentExists: true });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());

    await submit(dialog, user);

    expect(await within(dialog).findByText(/already owns the fileset/)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeInTheDocument();
    expect(created).toHaveLength(0);
  });

  it('offers to replace an orphaned fileset, and replaces it on the next submit', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix({ filesetExists: true });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());

    await submit(dialog, user);
    expect(await within(dialog).findByText(/no agent owns it/)).toBeInTheDocument();

    const replace = await within(dialog).findByRole('button', { name: 'Replace and register' });
    await user.click(replace);

    await waitFor(() => expect(created).toHaveLength(1));
  });

  it('rejects a directory with no agent config at the top level', async () => {
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [makeFile('calc-agent/mcps/calculator.py', 'print(1)\n')]);

    expect(await within(dialog).findByText(/has no agent config/)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('ignores a slower selection that a newer one replaced', async () => {
    mockHelix();
    const gate = deferredFile(
      'slow-agent/agent.yaml',
      'config_format: nemo-agents-spec-v1\nname: slow\n'
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [gate.file]);
    pickDirectory(dialog, DEFAULT_FILES);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());

    gate.release();
    await waitFor(() => expect(gate.read()).toBe(true));

    expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument();
    expect(within(dialog).getByText(/calc-agent — 2 files/)).toBeInTheDocument();
  });

  it('cannot submit the previous directory while a new one is validated', async () => {
    mockHelix();
    const gate = deferredFile(
      'slow-agent/agent.yaml',
      'config_format: nemo-agents-spec-v1\nname: slow\n'
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled();

    pickDirectory(dialog, [gate.file]);

    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled()
    );

    gate.release();
    await waitFor(() => expect(within(dialog).getByDisplayValue('slow')).toBeInTheDocument());
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled();
  });

  it('clears the previous failure when a new directory is picked', async () => {
    const user = userEvent.setup();
    mockHelix({ filesetExists: true, agentExists: true });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());
    await submit(dialog, user);
    expect(await within(dialog).findByText(/already owns the fileset/)).toBeInTheDocument();

    pickDirectory(dialog, DEFAULT_FILES);

    await waitFor(() =>
      expect(within(dialog).queryByText(/already owns the fileset/)).not.toBeInTheDocument()
    );
  });

  it('rejects a directory holding a file that is not text', async () => {
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    const binary = new File([new Uint8Array([0xff, 0xfe, 0x00])], 'logo.bin');
    Object.defineProperty(binary, 'webkitRelativePath', { value: 'calc-agent/logo.bin' });
    pickDirectory(dialog, [makeFile('calc-agent/agent.yaml', FABRIC_YAML), binary]);

    expect(await within(dialog).findByText(/is not a text file/)).toBeInTheDocument();
  });
});

describe('NewAgentModal model availability', () => {
  const GATEWAY_MODEL_YAML = `${FABRIC_YAML}models:
  default:
    provider: nvidia
    model: llama
    base_url: ${PLATFORM_BASE_URL}/apis/inference-gateway/v2/workspaces/${workspace}/model/llama/-/v1
`;

  it('warns when the chosen model does not exist, but still registers', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix({ missingModels: [`${workspace}/gone`] });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [makeFile('calc-agent/agent.yaml', DEFAULT_MODEL_YAML)]);
    fireEvent.change(await within(dialog).findByLabelText('Model'), {
      target: { value: `${workspace}/gone` },
    });

    expect(await within(dialog).findByTestId('agent-model-warning')).toHaveTextContent(
      `Model ${workspace}/gone does not exist.`
    );
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled();
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
  });

  it('does not warn when the chosen model is served', async () => {
    const { providerLookups } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [makeFile('calc-agent/agent.yaml', DEFAULT_MODEL_YAML)]);
    fireEvent.change(await within(dialog).findByLabelText('Model'), {
      target: { value: `${workspace}/fine` },
    });

    // Register does not wait on the lookups, so wait for the last one before checking.
    await waitFor(() => expect(providerLookups).toContain(`${workspace}/build`));
    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled()
    );
    expect(within(dialog).queryByTestId('agent-model-warning')).not.toBeInTheDocument();
  });

  it("warns with the provider's reason when a model the upload names has a failed provider", async () => {
    mockHelix({ providerStatus: 'ERROR' });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [makeFile('calc-agent/agent.yaml', GATEWAY_MODEL_YAML)]);

    expect(await within(dialog).findByTestId('agent-model-warning')).toHaveTextContent(
      `Provider ${workspace}/build is ERROR: bad key.`
    );
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled();
  });

  it('drops the warning once the upload is replaced', async () => {
    mockHelix({ missingModels: [`${workspace}/llama`] });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [makeFile('calc-agent/agent.yaml', GATEWAY_MODEL_YAML)]);
    await within(dialog).findByTestId('agent-model-warning');

    pickDirectory(dialog);

    await waitFor(() =>
      expect(within(dialog).queryByTestId('agent-model-warning')).not.toBeInTheDocument()
    );
  });
});

describe('NewAgentModal with a platform default model', () => {
  const PLATFORM_MODEL = `${workspace}/platform-model`;

  beforeEach(() => {
    platformEnv.defaultModel = PLATFORM_MODEL;
  });

  afterEach(() => {
    platformEnv.defaultModel = '';
  });

  const typeRepo = async (dialog: HTMLElement, user: ReturnType<typeof userEvent.setup>) => {
    await user.type(
      within(dialog).getByRole('textbox', { name: 'Repository URL' }),
      'github.com/owner/repo'
    );
    await user.tab();
  };

  it('preselects it for an upload that defers to the default model, and registers with it', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [makeFile('calc-agent/agent.yaml', DEFAULT_MODEL_YAML)]);

    expect(await within(dialog).findByLabelText('Model')).toHaveValue(PLATFORM_MODEL);
    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled()
    );
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0]?.config?.models?.default?.model).toBe(PLATFORM_MODEL);
  });

  it('registers a repository that defers to the default model on the first attempt', async () => {
    const user = userEvent.setup();
    const { created, deleted } = mockHelix({ repository: { 'agent.yaml': DEFAULT_MODEL_YAML } });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);

    expect(await within(dialog).findByLabelText('Model')).toHaveValue(PLATFORM_MODEL);
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0]?.config?.models?.default?.model).toBe(PLATFORM_MODEL);
    expect(deleted).toHaveLength(0);
  });

  it('warns when the preselected model does not exist for a repository, but still registers', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix({
      missingModels: [PLATFORM_MODEL],
      repository: { 'agent.yaml': DEFAULT_MODEL_YAML },
    });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);

    expect(await within(dialog).findByTestId('agent-model-warning')).toHaveTextContent(
      `Model ${PLATFORM_MODEL} does not exist.`
    );
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
  });

  it('leaves a repository model that agent.yaml names explicitly alone', async () => {
    const user = userEvent.setup();
    const explicitYaml = DEFAULT_MODEL_YAML.replace(
      '${NEMO_DEFAULT_MODEL}',
      'other/explicit-model'
    );
    const { created } = mockHelix({ repository: { 'agent.yaml': explicitYaml } });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await within(dialog).findByLabelText('Model');
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0]?.config?.models?.default?.model).toBe('other/explicit-model');
  });
});

describe('NewAgentModal oversized pick', () => {
  it('rejects a directory far larger than an agent, naming the count', async () => {
    mockHelix();
    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);

    const pickedCount = MAX_PICKED_FILES + 1;
    fireEvent.change(within(dialog).getByTestId('agent-directory-input'), {
      target: {
        files: Array.from(
          { length: pickedCount },
          (_, index) => new File([''], `file-${index}.py`)
        ),
      },
    });

    expect(
      await within(dialog).findByText(new RegExp(`${pickedCount.toLocaleString()} files`))
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });
});

describe('NewAgentModal Git import', () => {
  const typeRepo = async (
    dialog: HTMLElement,
    user: ReturnType<typeof userEvent.setup>,
    spec = 'github.com/owner/repo'
  ) => {
    await user.type(within(dialog).getByRole('textbox', { name: 'Repository URL' }), spec);
    await user.tab();
  };

  it('does not let a typed repository submit from the upload tab', async () => {
    const user = userEvent.setup();
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled()
    );

    await openUploadTab(dialog);

    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('backs the spec fileset with the repository instead of uploading files', async () => {
    const user = userEvent.setup();
    const { uploaded, created, filesets } = mockHelix({
      repository: { 'agents/calc/agent.yaml': FABRIC_YAML },
    });

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'github.com/owner/repo@v2#agents/calc');
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0]?.labels).toEqual({ [AGENT_SOURCE_LABEL_KEY]: AgentSource.GitHub });
    expect(uploaded).toHaveLength(0);
    expect(filesets[0]?.storage).toEqual({
      type: 'github',
      owner: 'owner',
      repo: 'repo',
      revision: 'v2',
      path: 'agents/calc',
    });
  });

  it('leaves the repository import for the new agent, not sitting on the open modal', async () => {
    const user = userEvent.setup();
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await waitFor(() => expect(within(dialog).getByDisplayValue('repo')).toBeInTheDocument());
    await submit(dialog, user);

    expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    expect(await screen.findByText(/Agent "repo" created/)).toBeInTheDocument();
  });

  it('names the agent after the repository so the fileset name is settled up front', async () => {
    const user = userEvent.setup();
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'github.com/owner/my-repo');

    await waitFor(() => expect(within(dialog).getByDisplayValue('my-repo')).toBeInTheDocument());
  });

  it('says why a repository it cannot read is not accepted, once the field is left', async () => {
    const user = userEvent.setup();
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await user.type(
      within(dialog).getByRole('textbox', { name: 'Repository URL' }),
      'https://gitlab.com/owner/repo'
    );

    expect(within(dialog).queryByText(/is not a GitHub repository/)).not.toBeInTheDocument();

    await user.tab();

    expect(await within(dialog).findByText(/is not a GitHub repository/)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  const isHostKeyScan = async (request: Request): Promise<boolean> => {
    const { storage } = (await request.clone().json()) as {
      storage: { type?: string; known_hosts?: string };
    };
    return storage.type === 'git' && !storage.known_hosts;
  };

  // Lookups that read the repository fall through to mockHelix's find-files handler.
  const onHostKeyLookup = (
    resolver: (info: { request: Request }) => Response | Promise<Response>
  ) =>
    http.post(FIND_FILES_URL, async ({ request }) => {
      if (!(await isHostKeyScan(request))) {
        return undefined;
      }
      return resolver({ request });
    });

  it('offers only GitHub, without a host-key lookup, while Git over SSH is off', async () => {
    mockFeatureFlags({ gitAgentsEnabled: false });
    const user = userEvent.setup();
    const helix = mockHelix();
    const lookups: Request[] = [];
    server.use(
      onHostKeyLookup(({ request }) => {
        lookups.push(request);
        return HttpResponse.json({ host_keys: [] });
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('tab', { name: 'Register from GitHub' }));
    const repository = within(dialog).getByRole('textbox', { name: 'Repository URL' });
    expect(repository).toHaveAttribute('placeholder', 'github.com/owner/repo');
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');

    expect(await within(dialog).findByText(/is not a GitHub repository/)).toBeInTheDocument();
    expect(within(dialog).queryByText('SSH private key')).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
    expect(lookups).toHaveLength(0);
    expect(helix.lookups).toHaveLength(0);
  });

  const mockHostKeys = () =>
    server.use(
      onHostKeyLookup(async ({ request }) => {
        const body = (await request.json()) as { storage: { url: string } };
        const host = sshHostOf(body.storage.url);
        return HttpResponse.json({
          host_keys: [
            {
              key_type: 'ssh-ed25519',
              fingerprint: 'SHA256:tpqkiXZfC92uxW2cbtsytSTUAkCrBCJ29o5pXdMIdY4',
              known_hosts_line: `${host} ssh-ed25519 AAAA`,
            },
            {
              key_type: 'ssh-rsa',
              fingerprint: 'SHA256:RzFdjL/XAZiJOYD4zCgQaXfJsyc5cqzncSHK0A6m1kY',
              known_hosts_line: `${host} ssh-rsa BBBB`,
            },
          ],
        });
      })
    );

  const trustHost = async (dialog: HTMLElement, user: ReturnType<typeof userEvent.setup>) =>
    user.click(
      await within(dialog).findByRole(
        'checkbox',
        { name: /fingerprint matches/ },
        { timeout: 3000 }
      )
    );

  const chooseKey = async (
    dialog: HTMLElement,
    user: ReturnType<typeof userEvent.setup>,
    key = 'huggingface-token'
  ) => {
    await user.click(within(dialog).getAllByRole('combobox')[0] as HTMLElement);
    await user.click(await screen.findByRole('option', { name: key }));
  };

  const registerEnabled = (dialog: HTMLElement) =>
    waitFor(() => expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled(), {
      timeout: 3000,
    });

  it('backs the spec fileset with an SSH remote, its key, and the host key it confirmed', async () => {
    const user = userEvent.setup();
    const { filesets, created } = mockHelix({ repository: { 'calc/agent.yaml': FABRIC_YAML } });
    mockHostKeys();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git@v2#calc');

    expect(within(dialog).getByText('SSH private key')).toBeInTheDocument();
    expect(
      await within(dialog).findByText('ED25519 key fingerprint', undefined, { timeout: 3000 })
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(/Studio has not connected to gitlab\.example\.com before/)
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('textbox', { name: 'Name' })).toBeDisabled();
    expect(
      within(dialog).getByText('SHA256:tpqkiXZfC92uxW2cbtsytSTUAkCrBCJ29o5pXdMIdY4')
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    expect(within(dialog).queryByText(/RzFdjL/)).not.toBeInTheDocument();

    await user.click(within(dialog).getByRole('checkbox', { name: /fingerprint matches/ }));
    await waitFor(() =>
      expect(within(dialog).getByRole('textbox', { name: 'Name' })).toHaveValue('calc')
    );
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    await chooseKey(dialog, user);
    await registerEnabled(dialog);
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(filesets[0]?.storage).toEqual({
      type: 'git',
      url: 'git@gitlab.example.com:acme/agents.git',
      revision: 'v2',
      path: 'calc',
      ssh_key_secret: 'huggingface-token',
      known_hosts: HOST_KEY_LINE,
    });
    expect(created[0]?.labels).toEqual({ [AGENT_SOURCE_LABEL_KEY]: AgentSource.Git });
  });

  it('keeps Register disabled while the host key is being looked up', async () => {
    const user = userEvent.setup();
    mockHelix();
    let answer: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      answer = resolve;
    });
    server.use(
      onHostKeyLookup(async () => {
        await answered;
        return HttpResponse.json({
          host_keys: [
            { key_type: 'ssh-ed25519', fingerprint: 'SHA256:abc', known_hosts_line: HOST_KEY_LINE },
          ],
        });
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);

    expect(within(dialog).getByText('Fetching host key…')).toBeInTheDocument();
    expect(
      within(dialog).queryByRole('checkbox', { name: /fingerprint matches/ })
    ).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    answer();

    expect(
      await within(dialog).findByRole(
        'checkbox',
        { name: /fingerprint matches/ },
        { timeout: 3000 }
      )
    ).not.toBeChecked();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('withdraws trust as soon as the host in the URL changes', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);
    await registerEnabled(dialog);

    const repository = within(dialog).getByRole('textbox', { name: 'Repository URL' });
    await user.clear(repository);
    await user.type(repository, 'git@evil.example.com:acme/agents.git');

    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
    expect(within(dialog).queryByTestId('host-key-confirmation')).not.toBeInTheDocument();
    expect(within(dialog).queryByText('Fetching host key…')).not.toBeInTheDocument();

    await user.tab();

    expect(
      await within(dialog).findByRole('checkbox', {
        name: 'The fingerprint matches. Trust evil.example.com.',
      })
    ).not.toBeChecked();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('waits for the repository field to be left before looking up a new host', async () => {
    const user = userEvent.setup();
    mockHelix();
    const scans: Request[] = [];
    server.use(
      onHostKeyLookup(({ request }) => {
        scans.push(request);
        return HttpResponse.json({ host_keys: [] });
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await waitFor(() => expect(scans).toHaveLength(1));

    const repository = within(dialog).getByRole('textbox', { name: 'Repository URL' });
    await user.clear(repository);
    await user.type(repository, 'git@other.example.com:acme/agents.git');
    expect(within(dialog).queryByText('Fetching host key…')).not.toBeInTheDocument();
    expect(scans).toHaveLength(1);

    await user.tab();

    await waitFor(() => expect(scans).toHaveLength(2));
    expect(await scans[1].json()).toMatchObject({
      storage: { url: 'git@other.example.com:acme/agents.git' },
    });
  });

  it('looks up the host key from the URL alone, before an SSH key is chosen', async () => {
    const user = userEvent.setup();
    mockHelix();
    const scans: unknown[] = [];
    server.use(
      onHostKeyLookup(async ({ request }) => {
        scans.push(await request.json());
        return HttpResponse.json({ host_keys: [] });
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');

    await waitFor(() => expect(scans).toHaveLength(1));
    expect(scans[0]).toEqual({
      storage: { type: 'git', url: 'git@gitlab.example.com:acme/agents.git' },
    });
  });

  it('keeps the host trusted without scanning again when another key is chosen', async () => {
    const user = userEvent.setup();
    mockHelix();
    const scans: unknown[] = [];
    server.use(
      onHostKeyLookup(async ({ request }) => {
        scans.push(await request.json());
        return HttpResponse.json({
          host_keys: [
            { key_type: 'ssh-ed25519', fingerprint: 'SHA256:abc', known_hosts_line: HOST_KEY_LINE },
          ],
        });
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);
    await registerEnabled(dialog);

    await chooseKey(dialog, user, 'openai-api-key');

    await registerEnabled(dialog);
    expect(within(dialog).getByRole('checkbox', { name: /fingerprint matches/ })).toBeChecked();
    expect(scans).toHaveLength(1);
  });

  it('sends a GitHub SSH clone URL to GitHub with an access token, not an SSH key', async () => {
    const user = userEvent.setup();
    const { filesets } = mockHelix();
    const scans: unknown[] = [];
    server.use(
      onHostKeyLookup(async ({ request }) => {
        scans.push(await request.json());
        return HttpResponse.json({ host_keys: [] });
      }),
      http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML))
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@github.com:acme/agents.git');

    expect(within(dialog).getByText('Access token secret')).toBeInTheDocument();
    expect(within(dialog).queryByText('SSH private key')).not.toBeInTheDocument();
    await registerEnabled(dialog);
    await submit(dialog, user);

    await waitFor(() => expect(filesets).toHaveLength(1));
    expect(filesets[0]?.storage).toEqual({ type: 'github', owner: 'acme', repo: 'agents' });
    expect(scans).toHaveLength(0);
  });

  it('warns when a port typed in SCP form will be read as part of the path', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:12051/acme/agents.git');

    expect(
      within(dialog).getByText(
        '12051 is read as part of the path, so Studio connects on port 22. To use port 12051, enter ssh://git@gitlab.example.com:12051/acme/agents.git'
      )
    ).toBeInTheDocument();
  });

  it('names the allowlist entry to add when the host is not allowed', async () => {
    const user = userEvent.setup();
    mockHelix();
    server.use(
      onHostKeyLookup(() =>
        HttpResponse.json(
          {
            detail: "Storage host or endpoint not in allowed list: Host 'ssh://gitlab.example.com'",
          },
          { status: 400 }
        )
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');

    expect(
      await within(dialog).findByText(/is not an allowed host/, undefined, { timeout: 3000 })
    ).toBeInTheDocument();
    expect(within(dialog).getByText('ssh://gitlab.example.com')).toBeInTheDocument();
    expect(within(dialog).getByText('files.allowed_external_hosts')).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('never sends an SSH key secret as a GitHub token', async () => {
    const user = userEvent.setup();
    const { filesets } = mockHelix();
    mockHostKeys();
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML)));

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    const repository = within(dialog).getByRole('textbox', { name: 'Repository URL' });
    await user.clear(repository);
    await user.type(repository, 'github.com/acme/agents');
    await user.tab();
    await registerEnabled(dialog);
    await submit(dialog, user);

    await waitFor(() => expect(filesets).toHaveLength(1));
    expect(filesets[0]?.storage).not.toHaveProperty('token_secret');
  });

  it('names the SSH key to check when the repository refuses it, without offering a retry', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix();
    mockHostKeys();
    server.use(
      http.get(UPLOAD_URL, () =>
        HttpResponse.json({ detail: 'Permission denied (publickey).' }, { status: 400 })
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);
    await registerEnabled(dialog);
    await submit(dialog, user);

    expect(
      await within(dialog).findByText(
        /Permission denied.*Also check that the key in "huggingface-token" can read this repository\./
      )
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(created).toHaveLength(0);
  });

  it('retries registration after the Git host is unreachable', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix();
    mockHostKeys();
    let reads = 0;
    server.use(
      http.get(UPLOAD_URL, () => {
        reads += 1;
        return reads === 1
          ? HttpResponse.json({ detail: 'could not reach the host' }, { status: 502 })
          : HttpResponse.text(FABRIC_YAML);
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);
    await registerEnabled(dialog);
    await submit(dialog, user);

    expect(await within(dialog).findByText(/could not reach the host/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Retry' }));

    await waitFor(() => expect(created).toHaveLength(1));
  });

  it('holds Register until a changed ref is committed by leaving the field', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git@v1');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);
    await registerEnabled(dialog);

    await user.type(within(dialog).getByRole('textbox', { name: 'Repository URL' }), '2');

    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
    expect(within(dialog).queryByTestId('host-key-confirmation')).not.toBeInTheDocument();

    await user.tab();

    await registerEnabled(dialog);
    expect(within(dialog).getByRole('checkbox', { name: /fingerprint matches/ })).toBeChecked();
  });

  it('retries a failed host key lookup instead of keeping the failure', async () => {
    const user = userEvent.setup();
    mockHelix();
    let allowed = false;
    server.use(
      onHostKeyLookup(() =>
        allowed
          ? HttpResponse.json({
              host_keys: [
                {
                  key_type: 'ssh-ed25519',
                  fingerprint: 'SHA256:abc',
                  known_hosts_line: HOST_KEY_LINE,
                },
              ],
            })
          : HttpResponse.json({ detail: 'could not reach the host' }, { status: 502 })
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    expect(
      await within(dialog).findByText(/Could not look up the host key/, undefined, {
        timeout: 3000,
      })
    ).toBeInTheDocument();

    allowed = true;
    await user.click(within(dialog).getByRole('button', { name: 'Retry' }));

    expect(
      await within(dialog).findByRole(
        'checkbox',
        { name: /fingerprint matches/ },
        { timeout: 3000 }
      )
    ).toBeInTheDocument();
  });

  it('asks for neither an SSH key nor host keys for a GitHub repository', async () => {
    const user = userEvent.setup();
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);

    expect(within(dialog).getByText('Access token secret')).toBeInTheDocument();
    expect(within(dialog).queryByTestId('host-key-confirmation')).not.toBeInTheDocument();
  });

  it('forgets trust and the repository when closed and reopened', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    const ReopenableModal = () => {
      const [open, setOpen] = useState(true);
      return (
        <>
          <Button type="button" onClick={() => setOpen(true)}>
            Reopen
          </Button>
          <NewAgentModal
            open={open}
            onClose={() => setOpen(false)}
            workspace={workspace}
            initialTab="git"
          />
        </>
      );
    };

    renderRoute(undefined, {
      history: getAgentsListRoute(workspace),
      routes: [{ path: ROUTES.workspace.agentsList, element: <ReopenableModal /> }],
    });
    const modalName = { name: /Register an agent/ };
    let dialog = await screen.findByRole('dialog', modalName);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);
    await registerEnabled(dialog);

    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog', modalName)).not.toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: 'Reopen' }));
    dialog = await screen.findByRole('dialog', modalName);

    expect(within(dialog).getByRole('textbox', { name: 'Repository URL' })).toHaveValue('');
    expect(within(dialog).queryByTestId('host-key-confirmation')).not.toBeInTheDocument();

    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);

    expect(
      await within(dialog).findByRole(
        'checkbox',
        { name: /fingerprint matches/ },
        { timeout: 3000 }
      )
    ).not.toBeChecked();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('scans the host again when reopened, so a rotated key is the one shown', async () => {
    const user = userEvent.setup();
    mockHelix();
    const fingerprints = ['SHA256:before', 'SHA256:after'];
    let scans = 0;
    server.use(
      onHostKeyLookup(() =>
        HttpResponse.json({
          host_keys: [
            {
              key_type: 'ssh-ed25519',
              fingerprint: fingerprints[scans++],
              known_hosts_line: HOST_KEY_LINE,
            },
          ],
        })
      )
    );
    const ReopenableModal = () => {
      const [open, setOpen] = useState(true);
      return (
        <>
          <Button type="button" onClick={() => setOpen(true)}>
            Reopen
          </Button>
          <NewAgentModal
            open={open}
            onClose={() => setOpen(false)}
            workspace={workspace}
            initialTab="git"
          />
        </>
      );
    };

    renderRoute(undefined, {
      history: getAgentsListRoute(workspace),
      routes: [{ path: ROUTES.workspace.agentsList, element: <ReopenableModal /> }],
    });
    const modalName = { name: /Register an agent/ };
    let dialog = await screen.findByRole('dialog', modalName);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    expect(await within(dialog).findByText(/SHA256:before/, {}, { timeout: 3000 })).toBeVisible();

    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog', modalName)).not.toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: 'Reopen' }));
    dialog = await screen.findByRole('dialog', modalName);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');

    expect(await within(dialog).findByText(/SHA256:after/, {}, { timeout: 3000 })).toBeVisible();
    expect(within(dialog).queryByText(/SHA256:before/)).not.toBeInTheDocument();
  });

  it('suggests a name and explains the key when creating an SSH key secret', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();

    renderModal();
    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/Calc_Bot.git');
    await user.click(within(dialog).getAllByRole('combobox')[0] as HTMLElement);
    await user.click(await screen.findByRole('menuitem', { name: 'New Secret' }));

    const secretDialog = await screen.findByRole('dialog', { name: 'Create Secret' });
    expect(within(secretDialog).getByRole('textbox', { name: 'Name' })).toHaveValue('ssh-calc_bot');
    expect(within(secretDialog).getByText(/including its BEGIN and END lines/)).toBeInTheDocument();
  });

  it('keeps the line breaks of a pasted SSH private key', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    const secrets: { value?: string }[] = [];
    server.use(
      http.post(SECRETS_URL, async ({ request }) => {
        const body = (await request.json()) as { name?: string; value?: string };
        secrets.push(body);
        return HttpResponse.json({ name: body.name, workspace });
      })
    );
    const key =
      '-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\nQyNTUxOQAAACD\n-----END OPENSSH PRIVATE KEY-----\n';

    renderModal();
    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await user.click(within(dialog).getAllByRole('combobox')[0] as HTMLElement);
    await user.click(await screen.findByRole('menuitem', { name: 'New Secret' }));

    const secretDialog = await screen.findByRole('dialog', { name: 'Create Secret' });
    await user.click(within(secretDialog).getByRole('textbox', { name: 'Value' }));
    await user.paste(key);
    await user.click(within(secretDialog).getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(secrets).toHaveLength(1));
    expect(secrets[0]?.value).toBe(key);
  });

  const AGENT_DIRECTORIES_REPO = {
    'README.md': '# agents\n',
    'mkdocs.yml': 'site_name: agents\n',
    'agents/calc/agent.yaml': FABRIC_YAML,
    'agents/support/support.yaml': FABRIC_YAML,
    'agents/support/prompts.yaml': 'greeting: hi\n',
    'agents/docs/config.yaml': 'name: docs\n',
    '.github/workflows/ci.yml': FABRIC_YAML,
    'node_modules/pkg/agent.yaml': FABRIC_YAML,
  };

  const openRepository = async (
    user: ReturnType<typeof userEvent.setup>,
    spec = 'github.com/owner/repo'
  ) => {
    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, spec);
    return dialog;
  };

  const agentDirectoryOptions = async (
    dialog: HTMLElement,
    user: ReturnType<typeof userEvent.setup>
  ) => {
    await user.click(await within(dialog).findByRole('combobox', { name: 'Agent directory' }));
    return within(await screen.findByRole('listbox', { name: 'Agent directory' }))
      .getAllByRole('option')
      .map((option) => option.textContent);
  };

  it('asks the files service for the agent configs once the repository field is left', async () => {
    const user = userEvent.setup();
    const { lookups, filesets } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await user.type(
      within(dialog).getByRole('textbox', { name: 'Repository URL' }),
      'github.com/owner/repo@main'
    );
    expect(lookups).toHaveLength(0);
    await user.tab();

    await waitFor(() => expect(lookups).toHaveLength(1));
    expect(lookups[0]).toEqual({
      storage: { type: 'github', owner: 'owner', repo: 'repo', revision: 'main' },
      file_name: 'agent.yaml',
      file_patterns: AGENT_CONFIG_PATTERNS,
      exclude: expect.arrayContaining(['.*', 'node_modules']),
      read_limit: MAX_DISCOVERED_CONFIG_READS,
    });
    expect(filesets).toHaveLength(0);
  });

  it('registers with a root config that is not named agent.yaml, reading only that file', async () => {
    const user = userEvent.setup();
    const { created, downloads } = mockHelix({
      repository: {
        'calc.yaml': FABRIC_YAML,
        'mkdocs.yml': 'site_name: calc\n',
        'tools/calc.py': '',
      },
    });

    const dialog = await openRepository(user);
    await waitFor(() =>
      expect(within(dialog).getByRole('combobox', { name: 'Agent directory' })).toHaveTextContent(
        'Repository root'
      )
    );
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0]).toMatchObject({ name: 'repo', config: { name: 'calc' } });
    expect(downloads).toEqual(['calc.yaml']);
  });

  it('offers the directories holding an agent config, whatever its name, before anything is created', async () => {
    const user = userEvent.setup();
    const { filesets, deleted } = mockHelix({ repository: AGENT_DIRECTORIES_REPO });

    const dialog = await openRepository(user, 'github.com/owner/repo@main');

    expect(await within(dialog).findByText('Choose the agent to register.')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
    expect(await agentDirectoryOptions(dialog, user)).toEqual(['agents/calc', 'agents/support']);
    expect(filesets).toHaveLength(0);
    expect(deleted).toHaveLength(0);
  });

  it('registers a chosen directory on the first attempt with the config file found in it', async () => {
    const user = userEvent.setup();
    const { created, filesets, downloads, lookups } = mockHelix({
      repository: AGENT_DIRECTORIES_REPO,
    });

    const dialog = await openRepository(user, 'github.com/owner/repo@main');
    await agentDirectoryOptions(dialog, user);
    await user.click(await screen.findByRole('option', { name: 'agents/support' }));

    expect(within(dialog).getByDisplayValue('owner/repo@main#agents/support')).toBeInTheDocument();
    expect(within(dialog).getByDisplayValue('support')).toBeInTheDocument();
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(filesets).toHaveLength(1);
    expect(filesets[0]?.storage).toMatchObject({ revision: 'main', path: 'agents/support' });
    expect(downloads).toEqual(['agents/support/support.yaml']);
    expect(lookups).toHaveLength(1);
  });

  it('looks only under the directory the repository URL names', async () => {
    const user = userEvent.setup();
    const { lookups } = mockHelix({ repository: AGENT_DIRECTORIES_REPO });

    const dialog = await openRepository(user, 'github.com/owner/repo#agents');

    expect(await agentDirectoryOptions(dialog, user)).toEqual(['agents/calc', 'agents/support']);
    expect(lookups[0]?.storage.path).toBe('agents');
  });

  it('says when the repository holds no agent config, and does not offer to register it', async () => {
    const user = userEvent.setup();
    const { filesets } = mockHelix({ repository: { 'mkdocs.yml': 'site_name: docs\n' } });

    const dialog = await openRepository(user);

    expect(
      await within(dialog).findByText(
        /No agent config found in owner\/repo\. An agent config is a YAML file that sets config_format: nemo-agents-spec-v1\./
      )
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/mkdocs\.yml must set/)).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
    expect(filesets).toHaveLength(0);
  });

  it('says when the repository root holds more than one agent config', async () => {
    const user = userEvent.setup();
    mockHelix({ repository: { 'a.yaml': FABRIC_YAML, 'b.yaml': FABRIC_YAML } });

    const dialog = await openRepository(user);

    expect(
      await within(dialog).findByText(
        /The repository root holds more than one agent config \(a\.yaml, b\.yaml\)\./
      )
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('names a directory whose agent.yaml is not a usable config, and still offers the rest', async () => {
    const user = userEvent.setup();
    mockHelix({
      repository: {
        'agents/calc/agent.yaml': 'config_format: nat-workflow-v1\n',
        'agents/support/agent.yaml': FABRIC_YAML,
      },
    });

    const dialog = await openRepository(user);

    expect(
      await within(dialog).findByText(/agents\/calc\/agent\.yaml must set config_format/)
    ).toBeInTheDocument();
    expect(await agentDirectoryOptions(dialog, user)).toEqual(['agents/support']);
  });

  it('says when directories went unchecked, and still lets Register try the one the URL names', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix({
      repository: { 'agent.yaml': FABRIC_YAML, 'agents/calc/agent.yaml': FABRIC_YAML },
    });
    server.use(
      http.post(FIND_FILES_URL, () =>
        HttpResponse.json({
          paths: ['agents/calc/agent.yaml', 'agents/later/agent.yaml'],
          contents: { 'agents/calc/agent.yaml': FABRIC_YAML },
        })
      )
    );

    const dialog = await openRepository(user);

    expect(
      await within(dialog).findByText(/Some directories were not checked, to stay within GitHub/)
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled();
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
  });

  it('shows why the lookup failed, offers a retry, and still lets Register try', async () => {
    const user = userEvent.setup();
    mockHelix({ repository: AGENT_DIRECTORIES_REPO });
    let failing = true;
    server.use(
      http.post(FIND_FILES_URL, () => {
        if (!failing) {
          return undefined;
        }
        return HttpResponse.json(
          {
            detail:
              'Storage backend unavailable: GitHub rate limit exhausted while reading owner/repo',
          },
          { status: 502 }
        );
      })
    );

    const dialog = await openRepository(user);

    expect(
      await within(dialog).findByText(
        /Could not look for agents in owner\/repo: Storage backend unavailable: GitHub rate limit exhausted while reading owner\/repo\./
      )
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled();

    failing = false;
    await user.click(within(dialog).getByRole('button', { name: 'Retry' }));

    expect(await agentDirectoryOptions(dialog, user)).toEqual(['agents/calc', 'agents/support']);
  });

  it('suggests a token when GitHub turns the lookup away', async () => {
    const user = userEvent.setup();
    mockHelix();
    server.use(
      http.post(FIND_FILES_URL, () =>
        HttpResponse.json(
          {
            detail: 'GitHub has no revision HEAD of owner/repo, or the token does not have access',
          },
          { status: 400 }
        )
      )
    );

    const dialog = await openRepository(user);

    expect(
      await within(dialog).findByText(
        /the token does not have access\. If the repository is private, choose an access token secret\./
      )
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  });

  it('looks again with the access token secret once one is chosen', async () => {
    const user = userEvent.setup();
    const { lookups } = mockHelix();

    const dialog = await openRepository(user);
    await waitFor(() => expect(lookups).toHaveLength(1));
    await user.click(within(dialog).getByRole('combobox', { name: 'Access token secret' }));
    await user.click(await screen.findByRole('option', { name: 'huggingface-token' }));

    await waitFor(() => expect(lookups).toHaveLength(2));
    expect(lookups[1]?.storage.token_secret).toBe('huggingface-token');
  });

  it('looks for agents in an SSH repository once its key is chosen and its host trusted', async () => {
    const user = userEvent.setup();
    const { created, filesets, downloads, lookups } = mockHelix({
      repository: AGENT_DIRECTORIES_REPO,
    });
    mockHostKeys();

    const dialog = await openRepository(user, 'git@gitlab.example.com:acme/agents.git@main');
    await chooseKey(dialog, user);
    await within(dialog).findByRole('checkbox', { name: /fingerprint matches/ }, { timeout: 3000 });
    expect(lookups).toHaveLength(0);
    expect(
      within(dialog).queryByRole('combobox', { name: 'Agent directory' })
    ).not.toBeInTheDocument();

    await trustHost(dialog, user);

    await waitFor(() => expect(lookups).toHaveLength(1));
    expect(lookups[0]?.storage).toEqual({
      type: 'git',
      url: 'git@gitlab.example.com:acme/agents.git',
      revision: 'main',
      ssh_key_secret: 'huggingface-token',
      known_hosts: HOST_KEY_LINE,
    });
    expect(await agentDirectoryOptions(dialog, user)).toEqual(['agents/calc', 'agents/support']);
    await user.click(await screen.findByRole('option', { name: 'agents/support' }));

    expect(
      within(dialog).getByDisplayValue('git@gitlab.example.com:acme/agents.git@main#agents/support')
    ).toBeInTheDocument();
    await registerEnabled(dialog);
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(filesets[0]?.storage).toMatchObject({ type: 'git', path: 'agents/support' });
    expect(downloads).toEqual(['agents/support/support.yaml']);
    expect(lookups).toHaveLength(1);
  });

  it('says directories went unchecked in an SSH repository without blaming GitHub', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    server.use(
      http.post(FIND_FILES_URL, async ({ request }) => {
        const { storage } = (await request.clone().json()) as { storage: { known_hosts?: string } };
        if (!storage.known_hosts) {
          return undefined;
        }
        return HttpResponse.json({
          paths: ['agents/calc/agent.yaml', 'agents/later/agent.yaml'],
          contents: { 'agents/calc/agent.yaml': FABRIC_YAML },
        });
      })
    );

    const dialog = await openRepository(user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    expect(
      await within(dialog).findByText(/Some directories were not checked\./)
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/GitHub's request limits/)).not.toBeInTheDocument();
  });

  it('rolls the fileset back when the config is missing at registration', async () => {
    const user = userEvent.setup();
    const { created, deleted } = mockHelix({ repository: {} });
    server.use(
      http.post(FIND_FILES_URL, () => HttpResponse.json({ detail: 'unavailable' }, { status: 502 }))
    );

    const dialog = await openRepository(user);
    await waitFor(() => expect(within(dialog).getByDisplayValue('repo')).toBeInTheDocument());
    await submit(dialog, user);

    expect(
      await within(dialog).findByText(
        /There is no agent\.yaml in owner\/repo\. An agent config is a YAML file that sets config_format/
      )
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/If the repository is private/)).not.toBeInTheDocument();
    expect(created).toHaveLength(0);
    await waitFor(() => expect(deleted).toContain(agentSpecFilesetName('repo')));
  });

  it('asks for a model before registering when the repository config defers to the default one', async () => {
    const user = userEvent.setup();
    const { created, deleted } = mockHelix({ repository: { 'agent.yaml': DEFAULT_MODEL_YAML } });

    const dialog = await openRepository(user);

    const model = await within(dialog).findByLabelText('Model');
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
    fireEvent.change(model, { target: { value: `${workspace}/my-model` } });
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0]?.config?.models?.default?.model).toBe(`${workspace}/my-model`);
    expect(deleted).toHaveLength(0);
  });

  it('asks for a model once registration finds the config defers to the default one, when the lookup failed', async () => {
    const user = userEvent.setup();
    const { created, deleted } = mockHelix({ repository: { 'agent.yaml': DEFAULT_MODEL_YAML } });
    server.use(
      http.post(FIND_FILES_URL, () => HttpResponse.json({ detail: 'unavailable' }, { status: 502 }))
    );

    const dialog = await openRepository(user);
    await waitFor(() => expect(within(dialog).getByDisplayValue('repo')).toBeInTheDocument());
    await submit(dialog, user);

    expect(
      await within(dialog).findByText(/No default model is selected\. Choose a model/)
    ).toBeInTheDocument();
    expect(created).toHaveLength(0);
    await waitFor(() => expect(deleted).toContain(agentSpecFilesetName('repo')));
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    fireEvent.change(within(dialog).getByLabelText('Model'), {
      target: { value: `${workspace}/my-model` },
    });
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0]?.config?.models?.default?.model).toBe(`${workspace}/my-model`);
  });

  it('keeps asking for a model when only the formatting of the repository URL changes', async () => {
    const user = userEvent.setup();
    mockHelix({ repository: { 'agent.yaml': DEFAULT_MODEL_YAML } });

    const dialog = await openRepository(user);
    await within(dialog).findByLabelText('Model');

    await user.type(within(dialog).getByRole('textbox', { name: 'Repository URL' }), ' ');

    expect(within(dialog).getByLabelText('Model')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('does not reuse a model chosen for an upload when importing a repository', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix({ repository: { 'agent.yaml': DEFAULT_MODEL_YAML } });
    server.use(
      http.post(FIND_FILES_URL, () => HttpResponse.json({ detail: 'unavailable' }, { status: 502 }))
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);
    pickDirectory(dialog, [makeFile('calc-agent/agent.yaml', DEFAULT_MODEL_YAML)]);
    fireEvent.change(await within(dialog).findByLabelText('Model'), {
      target: { value: `${workspace}/upload-model` },
    });

    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await submit(dialog, user);

    expect(
      await within(dialog).findByText(/No default model is selected\. Choose a model/)
    ).toBeInTheDocument();
    expect(created).toHaveLength(0);
  });

  it('reads a private repository with the chosen access token secret', async () => {
    const user = userEvent.setup();
    const { filesets } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await user.click(within(dialog).getByRole('combobox', { name: 'Access token secret' }));
    await user.click(await screen.findByRole('option', { name: 'huggingface-token' }));
    await submit(dialog, user);

    await waitFor(() => expect(filesets).toHaveLength(1));
    expect(filesets[0]?.storage).toMatchObject({ token_secret: 'huggingface-token' });
  });

  it('stores a new GitHub token from the modal and reads the repository with it', async () => {
    const user = userEvent.setup();
    const { filesets } = mockHelix();
    const secrets: { name?: string; value?: string }[] = [];
    server.use(
      http.post(SECRETS_URL, async ({ request }) => {
        const body = (await request.json()) as { name?: string; value?: string };
        secrets.push(body);
        return HttpResponse.json({ name: body.name, workspace });
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await user.click(within(dialog).getByRole('combobox', { name: 'Access token secret' }));
    await user.click(await screen.findByRole('menuitem', { name: 'New Secret' }));

    const secretDialog = await screen.findByRole('dialog', { name: 'Create Secret' });
    expect(within(secretDialog).getByRole('textbox', { name: 'Name' })).toHaveValue(
      'github-owner-repo'
    );
    expect(
      within(secretDialog).getByRole('link', { name: 'Create a token on GitHub' })
    ).toHaveAttribute('href', LINK_GITHUB_NEW_FINE_GRAINED_TOKEN);
    await user.type(
      within(secretDialog).getByLabelText('Value', { selector: 'input' }),
      'github_pat_abc'
    );
    await user.click(within(secretDialog).getByRole('button', { name: 'Create' }));

    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: 'Create Secret' })).not.toBeInTheDocument()
    );
    expect(secrets).toEqual([
      expect.objectContaining({ name: 'github-owner-repo', value: 'github_pat_abc' }),
    ]);
    await submit(dialog, user);

    await waitFor(() => expect(filesets).toHaveLength(1));
    expect(filesets[0]?.storage).toMatchObject({ token_secret: 'github-owner-repo' });
  });

  it('does not blame access when the repository read fails for another reason', async () => {
    const user = userEvent.setup();
    mockHelix();
    server.use(
      http.get(UPLOAD_URL, () => HttpResponse.json({ detail: 'unavailable' }, { status: 503 }))
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await submit(dialog, user);

    expect(
      await within(dialog).findByText(/Could not read agent\.yaml from owner\/repo\. unavailable/)
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/If the repository is private/)).not.toBeInTheDocument();
  });

  it('suggests a token when GitHub turns the repository away at setup', async () => {
    const user = userEvent.setup();
    const { filesets } = mockHelix();
    server.use(
      http.post(FILESETS_URL, () =>
        HttpResponse.json(
          { detail: 'GitHub has no repository owner/repo, or the token does not have access' },
          { status: 400 }
        )
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await submit(dialog, user);

    expect(
      await within(dialog).findByText(
        /the token does not have access\. If the repository is private, choose an access token secret\./
      )
    ).toBeInTheDocument();
    expect(filesets).toHaveLength(0);
  });

  it('says which secret could not read the repository', async () => {
    const user = userEvent.setup();
    mockHelix();
    server.use(
      http.post(FILESETS_URL, () =>
        HttpResponse.json(
          { detail: 'GitHub denied access to repository owner/repo' },
          { status: 400 }
        )
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await user.click(within(dialog).getByRole('combobox', { name: 'Access token secret' }));
    await user.click(await screen.findByRole('option', { name: 'huggingface-token' }));
    await submit(dialog, user);

    expect(
      await within(dialog).findByText(/token in "huggingface-token" can read this repository/)
    ).toBeInTheDocument();
  });

  it('shows the files service reason when GitHub fails after setup, without blaming the token', async () => {
    const user = userEvent.setup();
    mockHelix();
    server.use(
      http.get(UPLOAD_URL, () =>
        HttpResponse.json(
          { detail: 'Failed to connect to upstream storage backend' },
          { status: 502 }
        )
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await user.click(within(dialog).getByRole('combobox', { name: 'Access token secret' }));
    await user.click(await screen.findByRole('option', { name: 'huggingface-token' }));
    await submit(dialog, user);

    expect(
      await within(dialog).findByText(/Failed to connect to upstream storage backend/)
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/token in "huggingface-token"/)).not.toBeInTheDocument();
  });
});

describe('NewAgentModal initial tab', () => {
  it('opens on the requested tab', async () => {
    renderRoute(<NewAgentModal open onClose={vi.fn()} workspace={workspace} initialTab="git" />);

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });

    expect(
      within(dialog).getByRole('tab', { name: 'Register from Git', selected: true })
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('textbox', { name: 'Repository URL' })).toBeInTheDocument();
  });
});

describe('NewAgentModal folder drop', () => {
  const dirEntry = (name: string, fullPath: string, children: FileSystemEntry[]) =>
    ({
      name,
      fullPath,
      isFile: false,
      isDirectory: true,
      createReader: () => {
        let drained = false;
        return {
          readEntries: (resolve: (entries: FileSystemEntry[]) => void) => {
            resolve(drained ? [] : children);
            drained = true;
          },
        };
      },
    }) as unknown as FileSystemEntry;

  const fileEntry = (name: string, fullPath: string, contents: string) =>
    ({
      name,
      fullPath,
      isFile: true,
      isDirectory: false,
      file: (resolve: (file: File) => void) => resolve(new File([contents], name)),
    }) as unknown as FileSystemEntry;

  it('accepts a dropped folder, walking it into nested paths', async () => {
    const user = userEvent.setup();
    const { uploaded, created } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openUploadTab(dialog);

    const root = dirEntry('calc-agent', '/calc-agent', [
      fileEntry('agent.yaml', '/calc-agent/agent.yaml', FABRIC_YAML),
      dirEntry('mcps', '/calc-agent/mcps', [
        fileEntry('calculator.py', '/calc-agent/mcps/calculator.py', 'print(1)\n'),
      ]),
    ]);

    fireEvent.drop(within(dialog).getByTestId('agent-directory-dropzone'), {
      dataTransfer: { items: [{ kind: 'file', webkitGetAsEntry: () => root }], files: [] },
    });

    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect([...uploaded].sort()).toEqual(['agent.yaml', 'mcps/calculator.py']);
  });
});

describe('NewAgentModal imported traces tab', () => {
  const mockTraces = (agentNames: (string | undefined)[], registered: string[] = []) => {
    server.use(
      http.get('*/apis/intake/v2/workspaces/:workspace/traces', () =>
        HttpResponse.json({
          data: agentNames.map((agent_name, index) => ({
            trace_id: `t-${index}`,
            root_span_id: `s-${index}`,
            started_at: '2026-01-01T00:00:00Z',
            ...(agent_name ? { agent_name } : {}),
          })),
        })
      ),
      // The hook asks for each traced name; a 404 is how the API says "not registered".
      http.get('*/apis/agents/v2/workspaces/:workspace/agents/:name', ({ params }) => {
        const name = String(params['name']);
        return registered.includes(name)
          ? HttpResponse.json({ name, workspace })
          : new HttpResponse(null, { status: 404 });
      })
    );
  };

  const openTracesTab = async (dialog: HTMLElement, user: ReturnType<typeof userEvent.setup>) => {
    await user.click(within(dialog).getByRole('tab', { name: 'Register from traces' }));
  };

  it('offers each distinct agent seen in the traces', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockTraces(['billing-agent', 'billing-agent', 'research-agent', undefined]);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    await user.click(await within(dialog).findByRole('combobox', { name: /ingested traces/i }));
    // Deduped, and a trace with no agent contributes nothing.
    expect(await screen.findByRole('option', { name: 'billing-agent' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'research-agent' })).toBeInTheDocument();
    expect(screen.getAllByRole('option')).toHaveLength(2);
  });

  it('leaves out agents that are registered already', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockTraces(['billing-agent', 'research-agent'], ['research-agent']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    await user.click(await within(dialog).findByRole('combobox', { name: /ingested traces/i }));
    expect(await screen.findByRole('option', { name: 'billing-agent' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'research-agent' })).not.toBeInTheDocument();
  });

  it('mentions ingested agents in the help text only when there are some to offer', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockTraces(['billing-agent']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    expect(
      await within(dialog).findByText(/Or pick an agent that has already sent traces/)
    ).toBeInTheDocument();
  });

  it('hides the ingested-agent picker when no unregistered agent is left to offer', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockTraces(['research-agent'], ['research-agent']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    expect(await within(dialog).findByLabelText('Trace files')).toBeInTheDocument();
    expect(
      within(dialog).queryByRole('combobox', { name: /ingested traces/i })
    ).not.toBeInTheDocument();
    expect(within(dialog).queryByText('OR')).not.toBeInTheDocument();
    expect(within(dialog).queryByText(/Or pick an agent/)).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('offers the skill handoff as a secondary option behind the file import', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockTraces([]);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    const panel = within(within(dialog).getByRole('tabpanel'));
    expect(panel.getByText('Or have a coding agent import them with a skill')).toBeVisible();
    expect(panel.getByText(/Send my agent's telemetry/)).toBeInTheDocument();
    expect(panel.getByRole('button', { name: /expand/i })).toBeInTheDocument();
  });

  describe('registering from trace files', () => {
    const INGEST_ATIF_URL = '*/apis/intake/v2/workspaces/:workspace/ingest/atif';
    const INGEST_SPANS_URL = '*/apis/intake/v2/workspaces/:workspace/ingest/spans';

    const atifFile = (name: string, agent: string) =>
      new File(
        [JSON.stringify({ schema_version: 'ATIF-v1.5', agent: { name: agent }, steps: [] })],
        name,
        { type: 'application/json' }
      );

    const unnamedSpansFile = new File(
      [JSON.stringify([{ span_id: 's1', trace_id: 't1', started_at: '2026-01-01T00:00:00Z' }])],
      'spans.json',
      { type: 'application/json' }
    );

    const selectFiles = (dialog: HTMLElement, ...files: File[]) =>
      fireEvent.change(within(dialog).getByTestId('dropzone'), { target: { files } });

    const clickWhenEnabled = async (
      dialog: HTMLElement,
      user: ReturnType<typeof userEvent.setup>,
      name: string
    ) => {
      const button = within(dialog).getByRole('button', { name });
      await waitFor(() => expect(button).toBeEnabled());
      await user.click(button);
    };

    const captureIngestedAgents = () => {
      const agents: (string | undefined)[] = [];
      server.use(
        http.post(INGEST_ATIF_URL, async ({ request }) => {
          const body = (await request.json()) as { agent?: { name?: string } };
          agents.push(body.agent?.name);
          return HttpResponse.json({});
        }),
        http.post(INGEST_SPANS_URL, async ({ request }) => {
          const body = (await request.json()) as {
            spans: { attributes?: Record<string, unknown> }[];
          };
          body.spans.forEach((span) =>
            agents.push(span.attributes?.['gen_ai.agent.name'] as string | undefined)
          );
          return HttpResponse.json({});
        })
      );
      return agents;
    };

    it('imports the files and registers the agent they name in one step', async () => {
      const user = userEvent.setup();
      const { created, deployments } = mockHelix();
      mockTraces(['older-agent']);
      const ingested = captureIngestedAgents();

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, atifFile('trace.json', 'billing-agent'));

      expect(await within(dialog).findByTestId('traced-agents-to-register')).toHaveTextContent(
        'billing-agent'
      );
      expect(
        within(dialog).queryByRole('button', { name: 'Import files' })
      ).not.toBeInTheDocument();
      expect(
        within(dialog).queryByRole('combobox', { name: /ingested traces/i })
      ).not.toBeInTheDocument();
      await clickWhenEnabled(dialog, user, 'Register');

      expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
      expect(ingested).toEqual(['billing-agent']);
      expect(created).toEqual([
        {
          name: 'billing-agent',
          config: {},
          labels: { [AGENT_SOURCE_LABEL_KEY]: AgentSource.Traces },
        },
      ]);
      expect(deployments).toEqual([]);
    });

    it('registers every new agent the files name', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([]);
      captureIngestedAgents();

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(
        dialog,
        atifFile('a.json', 'billing-agent'),
        atifFile('b.json', 'research-agent')
      );

      expect(await within(dialog).findByTestId('traced-agents-to-register')).toHaveTextContent(
        'billing-agent, research-agent'
      );
      await clickWhenEnabled(dialog, user, 'Register');

      await waitFor(() => expect(created).toHaveLength(2));
      expect(created.map(({ name }) => name)).toEqual(['billing-agent', 'research-agent']);
    });

    it('asks for a name when the files name no agent and attributes the records to it', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([]);
      const ingested = captureIngestedAgents();

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, unnamedSpansFile);

      const nameInput = await within(dialog).findByRole('textbox', { name: 'Agent name' });
      expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
      await user.type(nameInput, 'span-agent');
      await clickWhenEnabled(dialog, user, 'Register');

      await waitFor(() => expect(created).toHaveLength(1));
      expect(created[0]).toMatchObject({ name: 'span-agent' });
      expect(ingested).toEqual(['span-agent']);
    });

    it('adds traces to an agent that is already registered without registering it again', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([], ['billing-agent']);
      const ingested = captureIngestedAgents();

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, atifFile('trace.json', 'billing-agent'));

      const choice = await within(dialog).findByTestId('existing-agent-choice');
      expect(
        within(choice).getByRole('radiogroup', { name: '"billing-agent" is already registered' })
      ).toBeInTheDocument();
      expect(within(choice).getByRole('radio', { name: 'Add to "billing-agent"' })).toBeChecked();
      await clickWhenEnabled(dialog, user, 'Import traces');

      expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
      expect(ingested).toEqual(['billing-agent']);
      expect(created).toEqual([]);
    });

    it('registers the traces as a new agent under a name the user picks', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([], ['billing-agent']);
      const ingested = captureIngestedAgents();

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, atifFile('trace.json', 'billing-agent'));

      const choice = await within(dialog).findByTestId('existing-agent-choice');
      await user.click(within(choice).getByRole('radio', { name: 'Register as a new agent' }));
      const nameInput = within(choice).getByRole('textbox', { name: 'New agent name' });
      expect(nameInput).toHaveValue('billing-agent');
      expect(
        await within(choice).findByText('An agent named "billing-agent" already exists.')
      ).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

      await user.clear(nameInput);
      await user.type(nameInput, 'billing-agent-v2');
      await clickWhenEnabled(dialog, user, 'Register');

      await waitFor(() => expect(created).toHaveLength(1));
      expect(created[0]).toMatchObject({ name: 'billing-agent-v2' });
      expect(ingested).toEqual(['billing-agent-v2']);
    });

    it('registers and attributes a typed name in its canonical form', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([]);
      const ingested = captureIngestedAgents();

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, unnamedSpansFile);

      await user.type(
        await within(dialog).findByRole('textbox', { name: 'Agent name' }),
        'My Span Agent'
      );
      expect(await within(dialog).findByText(/Registered as "my-span-agent"/)).toBeInTheDocument();
      await clickWhenEnabled(dialog, user, 'Register');

      await waitFor(() => expect(created).toHaveLength(1));
      expect(created[0]).toMatchObject({ name: 'my-span-agent' });
      expect(ingested).toEqual(['my-span-agent']);
    });

    it('asks for a valid name when the files name an agent that is not one', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([]);
      const ingested = captureIngestedAgents();

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, atifFile('trace.json', ' Billing Agent '));

      const nameInput = await within(dialog).findByRole('textbox', { name: 'Agent name' });
      await waitFor(() => expect(nameInput).toHaveValue('billing-agent'));
      expect(within(dialog).getByText(/isn't a valid agent name/)).toBeInTheDocument();
      await clickWhenEnabled(dialog, user, 'Register');

      await waitFor(() => expect(created).toHaveLength(1));
      expect(created[0]).toMatchObject({ name: 'billing-agent' });
      expect(ingested).toEqual(['billing-agent']);
    });

    it('says which agents failed to register when another one succeeded', async () => {
      const user = userEvent.setup();
      mockHelix();
      mockTraces([]);
      captureIngestedAgents();
      server.use(
        http.post(AGENTS_URL, async ({ request }) => {
          const body = (await request.json()) as { name?: string };
          if (body.name === 'research-agent') {
            return HttpResponse.json({ detail: 'nope' }, { status: 500 });
          }
          return HttpResponse.json({ name: body.name, workspace });
        })
      );

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(
        dialog,
        atifFile('a.json', 'billing-agent'),
        atifFile('b.json', 'research-agent')
      );
      await within(dialog).findByTestId('traced-agents-to-register');
      await clickWhenEnabled(dialog, user, 'Register');

      expect(
        await screen.findByText(/Could not register "research-agent"; their traces were imported/)
      ).toBeInTheDocument();
      expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    });

    it('registers only the agents whose traces imported', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([]);
      server.use(
        http.post(INGEST_ATIF_URL, async ({ request }) => {
          const body = (await request.json()) as { agent?: { name?: string } };
          if (body.agent?.name === 'research-agent') {
            return HttpResponse.json({ detail: 'rejected' }, { status: 422 });
          }
          return HttpResponse.json({});
        })
      );

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(
        dialog,
        atifFile('a.json', 'billing-agent'),
        atifFile('b.json', 'research-agent')
      );
      await within(dialog).findByTestId('traced-agents-to-register');
      await clickWhenEnabled(dialog, user, 'Register');

      expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
      expect(created.map(({ name }) => name)).toEqual(['billing-agent']);
    });

    it('holds Add to the existing agent while another file names an invalid agent', async () => {
      const user = userEvent.setup();
      mockHelix();
      mockTraces([], ['billing-agent']);

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, atifFile('a.json', 'billing-agent'), atifFile('b.json', ' Odd Name '));

      const choice = await within(dialog).findByTestId('existing-agent-choice');
      expect(
        await within(choice).findByText(/" Odd Name " isn't a valid agent name/)
      ).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: 'Import traces' })).toBeDisabled();

      await user.click(within(choice).getByRole('radio', { name: 'Register as a new agent' }));
      const nameInput = within(choice).getByRole('textbox', { name: 'New agent name' });
      await user.clear(nameInput);
      await user.type(nameInput, 'odd-name');
      await waitFor(() =>
        expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled()
      );
    });

    it('waits for the registration check before enabling Register', async () => {
      const user = userEvent.setup();
      mockHelix();
      mockTraces([]);
      captureIngestedAgents();
      let answer = () => {};
      const answered = new Promise<void>((resolve) => {
        answer = resolve;
      });
      server.use(
        http.get(AGENT_URL, async () => {
          await answered;
          return HttpResponse.json({ detail: 'not found' }, { status: 404 });
        })
      );

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, atifFile('trace.json', 'billing-agent'));

      await within(dialog).findByTestId('traced-agents-to-register');
      expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

      answer();

      await waitFor(() =>
        expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled()
      );
    });

    it('notes that chat completions keep their own agent when a name is typed', async () => {
      const user = userEvent.setup();
      mockHelix();
      mockTraces([]);

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(
        dialog,
        new File(
          [JSON.stringify({ request: { messages: [] }, response: { choices: [] } })],
          'chat.json',
          { type: 'application/json' }
        )
      );

      expect(
        await within(dialog).findByText(/Chat completions and OTLP protobufs keep the agent/)
      ).toBeInTheDocument();
    });

    it('keeps the files and registers nothing when the import fails', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([]);
      server.use(
        http.post(INGEST_ATIF_URL, () =>
          HttpResponse.json({ detail: 'Intake is down' }, { status: 500 })
        )
      );

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, atifFile('trace.json', 'billing-agent'));
      await clickWhenEnabled(dialog, user, 'Register');

      expect(await within(dialog).findByText(/Intake is down/)).toBeInTheDocument();
      expect(within(dialog).getByText('trace.json · ATIF')).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled();
      expect(created).toEqual([]);
    });

    it('does not register when Enter is pressed in the span source', async () => {
      const user = userEvent.setup();
      const { created } = mockHelix();
      mockTraces([]);

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, unnamedSpansFile);
      await user.type(await within(dialog).findByRole('textbox', { name: 'Agent name' }), 'a');

      await user.type(within(dialog).getByLabelText('Span source'), 'x{Enter}');

      expect(within(dialog).getByLabelText('Span source')).toHaveValue('studio-uploadx');
      expect(within(dialog).getByText('spans.json · Spans')).toBeInTheDocument();
      expect(screen.getByRole('dialog')).toBeInTheDocument();
      expect(created).toEqual([]);
    });

    it('holds the modal while the import is running', async () => {
      const user = userEvent.setup();
      mockHelix();
      mockTraces([]);
      let release = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      server.use(
        http.post(INGEST_ATIF_URL, async () => {
          await held;
          return HttpResponse.json({});
        })
      );

      renderModal();
      const dialog = await screen.findByRole('dialog');
      await openTracesTab(dialog, user);
      selectFiles(dialog, atifFile('trace.json', 'billing-agent'));
      await clickWhenEnabled(dialog, user, 'Register');

      await waitFor(() =>
        expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeDisabled()
      );
      const uploadTab = within(dialog).getByRole('tab', { name: 'Register with code upload' });
      expect(uploadTab).toBeDisabled();
      fireEvent.click(uploadTab);
      expect(within(dialog).getByRole('tab', { name: 'Register from traces' })).toHaveAttribute(
        'aria-selected',
        'true'
      );

      release();

      expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    });
  });

  it('leaves out a name whose registration could not be checked', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockTraces(['billing-agent', 'research-agent']);
    server.use(
      http.get('*/apis/agents/v2/workspaces/:workspace/agents/:name', ({ params }) =>
        params['name'] === 'research-agent'
          ? new HttpResponse(null, { status: 500 })
          : new HttpResponse(null, { status: 404 })
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    await user.click(await within(dialog).findByRole('combobox', { name: /ingested traces/i }));
    // Offering it would hand the user a create that collides if it is in fact registered.
    expect(await screen.findByRole('option', { name: 'billing-agent' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'research-agent' })).not.toBeInTheDocument();
  });

  it('drops a failed create once another agent is chosen', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockTraces(['billing-agent', 'research-agent']);
    server.use(http.post(AGENTS_URL, () => HttpResponse.json({ detail: 'nope' }, { status: 500 })));

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    await user.click(await within(dialog).findByRole('combobox', { name: /ingested traces/i }));
    await user.click(await screen.findByRole('option', { name: 'billing-agent' }));
    await submit(dialog, user);
    expect(await within(dialog).findByText(/nope|failed/i)).toBeInTheDocument();

    await user.click(within(dialog).getByRole('combobox', { name: /ingested traces/i }));
    await user.click(await screen.findByRole('option', { name: 'research-agent' }));

    await waitFor(() => expect(within(dialog).queryByText(/nope|failed/i)).not.toBeInTheDocument());
  });

  it('creates the chosen agent and cannot submit before one is chosen', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix();
    mockTraces(['billing-agent']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    await user.click(await within(dialog).findByRole('combobox', { name: /ingested traces/i }));
    await user.click(await screen.findByRole('option', { name: 'billing-agent' }));
    await user.click(within(dialog).getByRole('button', { name: 'Register' }));

    await waitFor(() => expect(created).toHaveLength(1));
    // Telemetry carries no config, and the platform defaults an empty one.
    expect(created[0]).toMatchObject({ name: 'billing-agent', config: {} });
  });

  it('never deploys an agent created from traces', async () => {
    const user = userEvent.setup();
    const { created, deployments } = mockHelix();
    mockTraces(['billing-agent']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);
    await user.click(await within(dialog).findByRole('combobox', { name: /ingested traces/i }));
    await user.click(await screen.findByRole('option', { name: 'billing-agent' }));
    await user.click(within(dialog).getByRole('button', { name: 'Register' }));

    expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    expect(created).toHaveLength(1);
    expect(deployments).toEqual([]);
  });
});

describe('NewAgentModal deploy after create', () => {
  const serveModes = (docker: { enabled: boolean; requires_image: boolean }) =>
    server.use(
      http.get(DEPLOYMENT_MODES_URL, () =>
        HttpResponse.json({
          data: [
            { mode: 'subprocess', enabled: true, requires_image: false },
            { mode: 'docker', ...docker },
            { mode: 'k8s', enabled: true, requires_image: true },
          ],
        })
      )
    );

  const pickAgent = async (dialog: HTMLElement) => {
    await openUploadTab(dialog);
    pickDirectory(dialog);
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());
  };

  it('deploys the new agent as a subprocess by default', async () => {
    const user = userEvent.setup();
    const { deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    expect(within(dialog).queryByRole('checkbox')).not.toBeInTheDocument();
    await submit(dialog, user);

    await waitFor(() =>
      expect(deployments).toEqual([{ agent: 'calc', deployment_mode: 'subprocess' }])
    );
  });

  it('holds the modal busy until the deployment request settles', async () => {
    const user = userEvent.setup();
    mockHelix();
    let release: (() => void) | undefined;
    server.use(
      http.post(DEPLOYMENTS_URL, async () => {
        await new Promise<void>((resolve) => (release = resolve));
        return HttpResponse.json({ agent: 'calc', name: 'calc-dep', workspace }, { status: 201 });
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    const register = within(dialog).getByRole('button', { name: 'Register' });
    await user.click(register);

    await waitFor(() => expect(release).toBeDefined());
    expect(register).toBeDisabled();
    expect(screen.queryByText('Agent detail page')).not.toBeInTheDocument();

    release?.();
    expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
  });

  const serveModeList = (modes: { mode: string; enabled: boolean; requires_image: boolean }[]) =>
    server.use(http.get(DEPLOYMENT_MODES_URL, () => HttpResponse.json({ data: modes })));

  it('defaults to a container runtime when the platform turns subprocess off', async () => {
    const user = userEvent.setup();
    serveModeList([
      { mode: 'subprocess', enabled: false, requires_image: false },
      { mode: 'docker', enabled: true, requires_image: false },
      { mode: 'k8s', enabled: true, requires_image: false },
    ]);
    const { deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    expect(await within(dialog).findByRole('combobox', { name: 'Runtime' })).toHaveTextContent(
      'Docker'
    );
    await submit(dialog, user);

    await waitFor(() =>
      expect(deployments).toEqual([{ agent: 'calc', deployment_mode: 'docker' }])
    );
  });

  it('builds an image, then deploys, when the only runtimes need one', async () => {
    const user = userEvent.setup();
    serveModeList([
      { mode: 'subprocess', enabled: false, requires_image: false },
      { mode: 'docker', enabled: true, requires_image: true },
      { mode: 'k8s', enabled: true, requires_image: true },
    ]);
    const { created, deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    expect(await within(dialog).findByRole('combobox', { name: 'Runtime' })).toHaveTextContent(
      'Docker'
    );
    await submit(dialog, user);

    expect(await screen.findByText('Build then deploy with docker')).toBeInTheDocument();
    expect(created).toHaveLength(1);
    expect(deployments).toEqual([]);
  });

  it('deploys a specific image when the platform can build no image for a runtime that needs one', async () => {
    const user = userEvent.setup();
    serveModeList([
      { mode: 'subprocess', enabled: false, requires_image: false },
      { mode: 'docker', enabled: true, requires_image: true },
      { mode: 'k8s', enabled: true, requires_image: true },
    ]);
    mockExecutionProfiles([{ profile: 'default', backend: 'docker' }]);
    const { created, deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    expect(await within(dialog).findByText(/can.t build images/)).toBeInTheDocument();
    expect(
      within(dialog).queryByRole('radio', { name: /Build from this agent/ })
    ).not.toBeInTheDocument();
    const register = within(dialog).getByRole('button', { name: 'Register' });
    expect(register).toBeDisabled();
    await user.type(
      within(dialog).getByRole('textbox', { name: 'Container Image' }),
      'nvcr.io/org/calc:1'
    );
    expect(register).toBeEnabled();
    await submit(dialog, user);

    await waitFor(() =>
      expect(deployments).toEqual([
        { agent: 'calc', deployment_mode: 'docker', image: 'nvcr.io/org/calc:1' },
      ])
    );
    expect(created).toHaveLength(1);
  });

  it('holds Register while the runtimes load', async () => {
    let releaseModes = () => {};
    const modesReleased = new Promise<void>((resolve) => {
      releaseModes = resolve;
    });
    server.use(
      http.get(DEPLOYMENT_MODES_URL, async () => {
        await modesReleased;
        return HttpResponse.json({
          data: [{ mode: 'subprocess', enabled: true, requires_image: false }],
        });
      })
    );
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    const register = within(dialog).getByRole('button', { name: 'Register' });
    expect(register).toBeDisabled();

    releaseModes();
    await waitFor(() => expect(register).toBeEnabled());
  });

  it('creates without deploying when the runtimes cannot be read', async () => {
    const user = userEvent.setup();
    server.use(http.get(DEPLOYMENT_MODES_URL, () => HttpResponse.json({}, { status: 403 })));
    const { created, deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    expect(await within(dialog).findByText(/created without being deployed/)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeEnabled();

    await submit(dialog, user);

    expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    expect(created).toHaveLength(1);
    expect(deployments).toEqual([]);
  });

  it('deploys once a retry reads the runtimes', async () => {
    const user = userEvent.setup();
    let failModes = true;
    server.use(
      http.get(DEPLOYMENT_MODES_URL, () =>
        failModes
          ? HttpResponse.json({}, { status: 403 })
          : HttpResponse.json({
              data: [{ mode: 'subprocess', enabled: true, requires_image: false }],
            })
      )
    );
    const { created, deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    await user.click(await within(dialog).findByRole('button', { name: 'Retry' }));

    failModes = false;
    await user.click(await within(dialog).findByRole('button', { name: 'Retry' }));
    await waitFor(() =>
      expect(within(dialog).queryByText(/Could not load the available runtimes/)).toBeNull()
    );
    await submit(dialog, user);

    expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    expect(created).toHaveLength(1);
    await waitFor(() => expect(deployments).toHaveLength(1));
  });

  it('deploys straight away with a runtime that has a default image', async () => {
    const user = userEvent.setup();
    serveModes({ enabled: true, requires_image: false });
    const { deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
    await user.click(await screen.findByRole('option', { name: 'Docker' }));
    await submit(dialog, user);

    await waitFor(() =>
      expect(deployments).toEqual([{ agent: 'calc', deployment_mode: 'docker' }])
    );
    expect(screen.queryByText(/Build then deploy/)).not.toBeInTheDocument();
  });

  it('hands a runtime with no default image to the agent page to build first', async () => {
    const user = userEvent.setup();
    serveModes({ enabled: true, requires_image: false });
    const { deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
    await user.click(await screen.findByRole('option', { name: 'Kubernetes' }));
    expect(
      await within(dialog).findByRole('radio', { name: /Build from this agent/ })
    ).toBeChecked();
    await submit(dialog, user);

    expect(await screen.findByText('Build then deploy with k8s')).toBeInTheDocument();
    expect(deployments).toEqual([]);
  });

  it('still offers a runtime with no default image when the platform cannot build one', async () => {
    const user = userEvent.setup();
    serveModes({ enabled: true, requires_image: false });
    mockExecutionProfiles([{ profile: 'default', backend: 'docker' }]);
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));

    expect(await screen.findByRole('option', { name: 'Docker' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Kubernetes' })).toBeInTheDocument();
  });

  it('still opens the new agent when deploying it fails', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix();
    server.use(
      http.post(DEPLOYMENTS_URL, () =>
        HttpResponse.json({ detail: 'no executor' }, { status: 400 })
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    await submit(dialog, user);

    expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    expect(created).toHaveLength(1);
    expect(
      await screen.findByText(/was created, but deploying it failed: no executor/)
    ).toBeInTheDocument();
  });
});
