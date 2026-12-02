// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Button } from '@nvidia/foundations-react-core';
import { getBuildThenDeployRequest } from '@studio/api/agents/buildThenDeploy';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { LINK_GITHUB_NEW_FINE_GRAINED_TOKEN } from '@studio/constants/links';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { server } from '@studio/mocks/node';
import { NewAgentModal } from '@studio/routes/agents/AgentsListRoute/NewAgentModal';
import { MAX_PICKED_FILES } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import { sshHostOf } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/git';
import { agentSpecFilesetName } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { getAgentsListRoute } from '@studio/routes/utils';
import { mockExecutionProfiles } from '@studio/tests/util/mockAgentDeploymentCapabilities';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { fireEvent, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';
import { useLocation } from 'react-router';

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

interface Scenario {
  filesetExists?: boolean;
  agentExists?: boolean;
}

const mockHelix = ({ filesetExists = false, agentExists = false }: Scenario = {}) => {
  const uploaded: string[] = [];
  const created: { name?: string; config?: { models?: { default?: { model?: string } } } }[] = [];
  const filesets: { storage?: unknown }[] = [];
  const deleted: string[] = [];
  const deployments: { agent?: string; deployment_mode?: string }[] = [];

  server.use(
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
    })
  );

  return { uploaded, created, filesets, deleted, deployments };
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
    const { created, deleted } = mockHelix();
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(DEFAULT_MODEL_YAML)));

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

  it('leaves a repository model that agent.yaml names explicitly alone', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix();
    const explicitYaml = DEFAULT_MODEL_YAML.replace(
      '${NEMO_DEFAULT_MODEL}',
      'other/explicit-model'
    );
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(explicitYaml)));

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
    const { uploaded, created, filesets } = mockHelix();
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML)));

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'github.com/owner/repo@v2#agents/calc');
    await waitFor(() => expect(within(dialog).getByDisplayValue('calc')).toBeInTheDocument());
    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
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
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML)));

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
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML)));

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

  // find-files without known_hosts is the host key lookup; with them it is the agent search.
  const isHostKeyLookup = async (request: Request) => {
    const body = (await request.clone().json()) as { storage?: { known_hosts?: string } };
    return !body.storage?.known_hosts;
  };

  const onHostKeyLookup = (
    resolver: (info: { request: Request }) => Response | Promise<Response>
  ) =>
    http.post(FIND_FILES_URL, async ({ request }) => {
      if (!(await isHostKeyLookup(request))) {
        return undefined;
      }
      return resolver({ request });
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

  const mockAgentSearch = (
    paths: string[],
    requests: unknown[] = [],
    answered: Promise<void> = Promise.resolve()
  ) =>
    server.use(
      http.post(FIND_FILES_URL, async ({ request }) => {
        if (await isHostKeyLookup(request)) {
          return undefined;
        }
        requests.push(await request.json());
        await answered;
        return HttpResponse.json({ revision: 'a'.repeat(40), paths });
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
    const { filesets, created } = mockHelix();
    mockHostKeys();
    mockAgentSearch(['calc/agent.yaml']);
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML)));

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
    mockAgentSearch(['agent.yaml']);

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
    await chooseKey(dialog, user);
    await waitFor(() => expect(scans).toHaveLength(1));

    const repository = within(dialog).getByRole('textbox', { name: 'Repository URL' });
    await user.clear(repository);
    await user.type(repository, 'git@other.example.com:acme/agents.git');
    expect(within(dialog).queryByText('Fetching host key…')).not.toBeInTheDocument();

    await user.tab();

    await waitFor(() => expect(scans).toHaveLength(2));
    expect(scans[1]).toMatchObject({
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

  it('shows a lone agent at the repository root read-only', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    mockAgentSearch(['agent.yaml']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);
    await registerEnabled(dialog);

    const directory = within(dialog).getByRole('combobox', { name: 'Agent directory' });
    expect(directory).toHaveTextContent('Repository root');
    expect(directory).toBeDisabled();
  });

  it('lets the one agent directory be chosen when the URL points elsewhere', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    mockAgentSearch(['agents/support/agent.yaml']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    const directory = within(dialog).getByRole('combobox', { name: 'Agent directory' });
    await waitFor(() => expect(directory).toBeEnabled(), { timeout: 3000 });
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
    expect(
      within(dialog).getByText(
        'The repository root has no agent.yaml. Choose the directory of the agent to register.'
      )
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Check again' })).not.toBeInTheDocument();
    expect(directory).not.toBeInvalid();
  });

  it('says which directory in the URL has no agent.yaml', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    mockAgentSearch(['agents/support/agent.yaml']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git#agents/billing');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    expect(
      await within(dialog).findByText(
        'agents/billing has no agent.yaml. Choose a directory that has one.',
        undefined,
        { timeout: 3000 }
      )
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('says the branch has no agent.yaml and checks again on request', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    const searches: unknown[] = [];
    let found: string[] = [];
    server.use(
      http.post(FIND_FILES_URL, async ({ request }) => {
        if (await isHostKeyLookup(request)) {
          return undefined;
        }
        searches.push(await request.json());
        return HttpResponse.json({ revision: 'a'.repeat(40), paths: found });
      })
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git@v2');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    expect(
      await within(dialog).findByText(
        'No agent.yaml on v2. Add one, or name another branch or tag after @ in the repository URL, then check again.',
        undefined,
        { timeout: 3000 }
      )
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    found = ['agent.yaml'];
    await user.click(within(dialog).getByRole('button', { name: 'Check again' }));

    await registerEnabled(dialog);
    expect(searches).toHaveLength(2);
    expect(within(dialog).queryByText(/No agent\.yaml on v2/)).not.toBeInTheDocument();
  });

  it('names the default branch when no ref is given and there is no agent.yaml', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    mockAgentSearch([]);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    expect(
      await within(dialog).findByText(/^No agent\.yaml on the default branch\./, undefined, {
        timeout: 3000,
      })
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  const mockAgentSearchFailure = (status: number, detail: string) =>
    server.use(
      http.post(FIND_FILES_URL, async ({ request }) => {
        if (await isHostKeyLookup(request)) {
          return undefined;
        }
        return HttpResponse.json({ detail }, { status });
      })
    );

  it('offers no retry for a key that cannot read the repository, and says which key', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    mockAgentSearchFailure(400, 'Access denied to storage backend: permission denied (publickey)');

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    expect(
      await within(dialog).findByText(
        /permission denied \(publickey\)\. Also check that the key in "huggingface-token" can read this repository\./,
        undefined,
        { timeout: 3000 }
      )
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('offers no retry for a ref the files service rejects', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    mockAgentSearchFailure(422, 'revision is not a valid ref');

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git@bad..ref');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    expect(
      await within(dialog).findByText(/revision is not a valid ref/, undefined, { timeout: 3000 })
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(within(dialog).queryByText(/Also check that the key/)).not.toBeInTheDocument();
  });

  it('offers a retry when the repository host could not be reached', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    mockAgentSearchFailure(502, 'Failed to connect to upstream storage backend');

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);
    await trustHost(dialog, user);

    expect(
      await within(dialog).findByText(/Failed to connect to upstream storage backend/, undefined, {
        timeout: 3000,
      })
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
    expect(within(dialog).queryByText(/Also check that the key/)).not.toBeInTheDocument();
  });

  it('keeps the host trusted without scanning again when another key is chosen', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockAgentSearch(['agent.yaml']);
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
    mockAgentSearch(['agent.yaml']);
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

  it('finds the agent directories before submit and only registers one that has agent.yaml', async () => {
    const user = userEvent.setup();
    const { filesets, created } = mockHelix();
    const searches: unknown[] = [];
    mockHostKeys();
    let answerSearch: () => void = () => {};
    const searchAnswered = new Promise<void>((resolve) => {
      answerSearch = resolve;
    });
    mockAgentSearch(
      ['agents/billing/agent.yaml', 'agents/support/agent.yaml'],
      searches,
      searchAnswered
    );
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML)));

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git@main');
    await trustHost(dialog, user);

    expect(
      await within(dialog).findByText(
        'Choose an SSH private key to look for agents in the repository.'
      )
    ).toBeInTheDocument();
    expect(searches).toHaveLength(0);

    await chooseKey(dialog, user);

    expect(
      await within(dialog).findByText('Looking for agents in the repository…')
    ).toBeInTheDocument();
    const directory = within(dialog).getByRole('combobox', { name: 'Agent directory' });
    expect(directory).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    answerSearch();

    await waitFor(() => expect(directory).toBeEnabled(), { timeout: 3000 });
    expect(searches).toEqual([
      {
        storage: {
          type: 'git',
          url: 'git@gitlab.example.com:acme/agents.git',
          revision: 'main',
          ssh_key_secret: 'huggingface-token',
          known_hosts: HOST_KEY_LINE,
        },
        file_name: 'agent.yaml',
      },
    ]);
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    await user.click(directory);
    await user.click(await screen.findByRole('option', { name: 'agents/support' }));

    expect(
      within(dialog).getByDisplayValue('git@gitlab.example.com:acme/agents.git@main#agents/support')
    ).toBeInTheDocument();
    await registerEnabled(dialog);
    expect(searches).toHaveLength(1);

    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(filesets[0]?.storage).toMatchObject({ revision: 'main', path: 'agents/support' });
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

  it('forgets trust, the repository and the found directories when closed and reopened', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockHostKeys();
    mockAgentSearch(['agents/support/agent.yaml']);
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
    expect(
      await within(dialog).findByText(/The repository root has no agent\.yaml/, undefined, {
        timeout: 3000,
      })
    ).toBeInTheDocument();

    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog', modalName)).not.toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: 'Reopen' }));
    dialog = await screen.findByRole('dialog', modalName);

    expect(within(dialog).getByRole('textbox', { name: 'Repository URL' })).toHaveValue('');
    expect(within(dialog).queryByTestId('host-key-confirmation')).not.toBeInTheDocument();
    expect(
      within(dialog).queryByRole('combobox', { name: 'Agent directory' })
    ).not.toBeInTheDocument();

    await typeRepo(dialog, user, 'git@gitlab.example.com:acme/agents.git');
    await chooseKey(dialog, user);

    expect(
      await within(dialog).findByRole(
        'checkbox',
        { name: /fingerprint matches/ },
        { timeout: 3000 }
      )
    ).not.toBeChecked();
    expect(within(dialog).getByRole('combobox', { name: 'Agent directory' })).toBeDisabled();
    expect(within(dialog).queryByText(/has no agent\.yaml/)).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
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

  it('offers the agent directories it finds when the root has no agent.yaml', async () => {
    const user = userEvent.setup();
    const { created, filesets, deleted } = mockHelix();
    let rootRead = true;
    server.use(
      http.get(UPLOAD_URL, () => {
        if (rootRead) {
          rootRead = false;
          return HttpResponse.json({ detail: 'not found' }, { status: 404 });
        }
        return HttpResponse.text(FABRIC_YAML);
      }),
      http.get(`${FILESET_URL}/files`, () =>
        HttpResponse.json({
          data: [
            { path: 'README.md', size: 1 },
            { path: 'agents/calc/agent.yaml', size: 1 },
            { path: 'agents/support/agent.yaml', size: 1 },
          ],
        })
      )
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user, 'github.com/owner/repo@main');
    await waitFor(() => expect(within(dialog).getByDisplayValue('repo')).toBeInTheDocument());
    await submit(dialog, user);

    expect(await within(dialog).findByText(/Choose an agent directory below/)).toBeInTheDocument();
    await waitFor(() => expect(deleted).toContain(agentSpecFilesetName('repo')));

    await user.click(within(dialog).getByRole('combobox', { name: 'Agent directory' }));
    await user.click(await screen.findByRole('option', { name: 'agents/support' }));

    expect(within(dialog).getByDisplayValue('owner/repo@main#agents/support')).toBeInTheDocument();
    expect(within(dialog).getByDisplayValue('support')).toBeInTheDocument();
    expect(within(dialog).queryByText(/Choose an agent directory below/)).not.toBeInTheDocument();

    await submit(dialog, user);

    await waitFor(() => expect(created).toHaveLength(1));
    expect(filesets.at(-1)?.storage).toMatchObject({ revision: 'main', path: 'agents/support' });
  });

  it('rolls the fileset back when the repository has no agent.yaml', async () => {
    const user = userEvent.setup();
    const { created, deleted } = mockHelix();
    server.use(
      http.get(UPLOAD_URL, () => HttpResponse.json({ detail: 'not found' }, { status: 404 })),
      http.get(`${FILESET_URL}/files`, () => HttpResponse.json({ data: [] }))
    );

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await waitFor(() => expect(within(dialog).getByDisplayValue('repo')).toBeInTheDocument());

    await submit(dialog, user);

    expect(
      await within(dialog).findByText(/no agent\.yaml anywhere in owner\/repo/)
    ).toBeInTheDocument();
    expect(
      within(dialog).queryByRole('combobox', { name: 'Agent directory' })
    ).not.toBeInTheDocument();
    expect(within(dialog).queryByText(/If the repository is private/)).not.toBeInTheDocument();
    expect(created).toHaveLength(0);
    await waitFor(() => expect(deleted).toContain(agentSpecFilesetName('repo')));
  });

  it('asks for a model once the repository agent.yaml turns out to defer to the default one', async () => {
    const user = userEvent.setup();
    const { created, deleted } = mockHelix();
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(DEFAULT_MODEL_YAML)));

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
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
    mockHelix();
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(DEFAULT_MODEL_YAML)));

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openGitTab(dialog);
    await typeRepo(dialog, user);
    await waitFor(() => expect(within(dialog).getByDisplayValue('repo')).toBeInTheDocument());
    await submit(dialog, user);
    await within(dialog).findByLabelText('Model');

    await user.type(within(dialog).getByRole('textbox', { name: 'Repository URL' }), ' ');

    expect(within(dialog).getByLabelText('Model')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();
  });

  it('does not reuse a model chosen for an upload when importing a repository', async () => {
    const user = userEvent.setup();
    const { created } = mockHelix();
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(DEFAULT_MODEL_YAML)));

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
    server.use(http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML)));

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
      http.get(UPLOAD_URL, () => HttpResponse.text(FABRIC_YAML)),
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

    await user.click(await within(dialog).findByRole('combobox', { name: /imported traces/i }));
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

    await user.click(await within(dialog).findByRole('combobox', { name: /imported traces/i }));
    expect(await screen.findByRole('option', { name: 'billing-agent' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'research-agent' })).not.toBeInTheDocument();
  });

  it('shows the import prompt when no unregistered agent is left to offer', async () => {
    const user = userEvent.setup();
    mockHelix();
    mockTraces(['research-agent'], ['research-agent']);

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await openTracesTab(dialog, user);

    expect(await within(dialog).findByTestId('no-traced-agents')).toHaveTextContent(
      'intake trace import skill'
    );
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

    await user.click(await within(dialog).findByRole('combobox', { name: /imported traces/i }));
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

    await user.click(await within(dialog).findByRole('combobox', { name: /imported traces/i }));
    await user.click(await screen.findByRole('option', { name: 'billing-agent' }));
    await submit(dialog, user);
    expect(await within(dialog).findByText(/nope|failed/i)).toBeInTheDocument();

    await user.click(within(dialog).getByRole('combobox', { name: /imported traces/i }));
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

    await user.click(await within(dialog).findByRole('combobox', { name: /imported traces/i }));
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
    await user.click(await within(dialog).findByRole('combobox', { name: /imported traces/i }));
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
    expect(within(dialog).getByRole('checkbox', { name: 'Deploy after creating' })).toBeChecked();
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

  it('creates without deploying when the box is cleared', async () => {
    const user = userEvent.setup();
    const { created, deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    await user.click(within(dialog).getByRole('checkbox', { name: 'Deploy after creating' }));
    await submit(dialog, user);

    expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    expect(created).toHaveLength(1);
    expect(deployments).toEqual([]);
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

  it('creates without deploying when the platform can build no image for a runtime that needs one', async () => {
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
    await waitFor(() =>
      expect(
        within(dialog).queryByRole('checkbox', { name: 'Deploy after creating' })
      ).not.toBeInTheDocument()
    );
    await submit(dialog, user);

    expect(await screen.findByText('Agent detail page')).toBeInTheDocument();
    expect(created).toHaveLength(1);
    expect(deployments).toEqual([]);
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

  it('holds Register when the runtimes cannot be read until deploying is unchecked', async () => {
    const user = userEvent.setup();
    server.use(http.get(DEPLOYMENT_MODES_URL, () => HttpResponse.json({}, { status: 403 })));
    const { created, deployments } = mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    expect(
      await within(dialog).findByText(/Could not load the available runtimes/)
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Register' })).toBeDisabled();

    await user.click(within(dialog).getByRole('checkbox', { name: 'Deploy after creating' }));
    expect(within(dialog).queryByText(/Could not load the available runtimes/)).toBeNull();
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
    const register = within(dialog).getByRole('button', { name: 'Register' });
    await user.click(await within(dialog).findByRole('button', { name: 'Retry' }));
    expect(register).toBeDisabled();

    failModes = false;
    await user.click(await within(dialog).findByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(register).toBeEnabled());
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
      within(dialog).getAllByText(
        /Kubernetes runs a container image, and none is set\. Deploying will build an image/
      )
    ).not.toHaveLength(0);
    await submit(dialog, user);

    expect(await screen.findByText('Build then deploy with k8s')).toBeInTheDocument();
    expect(deployments).toEqual([]);
  });

  it('leaves out a runtime with no default image when the platform cannot build one', async () => {
    const user = userEvent.setup();
    serveModes({ enabled: true, requires_image: false });
    mockExecutionProfiles([{ profile: 'default', backend: 'docker' }]);
    mockHelix();

    renderModal();
    const dialog = await screen.findByRole('dialog');
    await pickAgent(dialog);
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));

    expect(await screen.findByRole('option', { name: 'Docker' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'Kubernetes' })).not.toBeInTheDocument();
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
