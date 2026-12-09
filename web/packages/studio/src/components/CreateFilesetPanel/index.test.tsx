// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MockToastProvider } from '@nemo/common/src/tests/MockToastProvider';
import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { CreateFilesetPanel } from '@studio/components/CreateFilesetPanel';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { getDatasetDetailRoute } from '@studio/routes/utils';
import { render, screen } from '@studio/tests/util/render';
import { fireEvent, waitFor, within } from '@testing-library/react';
import userEvent, { type UserEvent } from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';

// DOM contract (see the panel implementation): tabs HuggingFace/NGC/GitHub/S3/Upload; textboxes
// "HuggingFace URL" | "NGC Catalog URL" | "GitHub URL" | "Location", "Name", "Description"; secret
// comboboxes "Token secret" | "API key secret" | "Access key ID secret" | "Secret access key secret";
// buttons "Create Dataset" ("Creating…" while pending), "Cancel", "Choose files", "Choose folder";
// hidden <input type=file> test ids create-fileset-files-input / create-fileset-folder-input.

const WS = 'default';
const FILESETS_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets`;
const SECRETS_URL = `${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/:workspace/secrets`;

const HF_URL = 'https://huggingface.co/datasets/tatsu-lab/alpaca';
const GITHUB_URL = 'https://github.com/tatsu-lab/stanford_alpaca';
const NGC_URL =
  'https://catalog.ngc.nvidia.com/orgs/nvidia/teams/nemotron-personas/resources/nemotron-personas-dataset-en_us/versions/0.0.2';

const URL_ERRORS = {
  hf: 'Enter a full HuggingFace repository URL',
  ngc: 'Enter an NGC catalog URL with an organization, team, and asset',
  invalidHf: 'Invalid URL source. Please enter a valid HuggingFace URL',
};
const NAME_REQUIRED = 'Enter a name for this Dataset';

const filesetRecord = (name: string, purpose = 'dataset'): FilesetOutput =>
  ({
    id: `fs-${name}`,
    name,
    workspace: WS,
    description: '',
    purpose,
    storage: { type: 'local' },
    metadata: {},
    custom_fields: {},
    project: WS,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  }) as FilesetOutput;

type Body = Record<string, unknown> & { storage?: Record<string, unknown> };

/** Records create POST bodies and upload PUT paths; returns the created record. */
function recordRequests() {
  const posts: Body[] = [];
  const puts: string[] = [];
  server.use(
    http.post(FILESETS_URL, async ({ request }) => {
      const body = (await request.json()) as Body;
      posts.push(body);
      return HttpResponse.json(filesetRecord(body.name as string));
    }),
    http.put(`${FILESETS_URL}/:name/-/*`, ({ request }) => {
      puts.push(decodeURIComponent(new URL(request.url).pathname.split('/-/')[1]));
      return new HttpResponse(null, { status: 200 });
    })
  );
  return { posts, puts };
}

/** MSW answer for the `filter[name]` uniqueness check: `existing` names are taken (any purpose). */
const existingFilesets = (...existing: FilesetOutput[]) =>
  http.get(FILESETS_URL, ({ request }) => {
    const name = new URL(request.url).searchParams.get('filter[name]');
    const data = existing.filter((fs) => fs.name === name);
    return HttpResponse.json({
      data,
      pagination: {
        page: 1,
        page_size: 1,
        current_page_size: data.length,
        total_pages: 1,
        total_results: data.length,
      },
    });
  });

/**
 * Create/upload/delete endpoints for the Upload rollback tests. A name reads as taken from its
 * POST until a successful DELETE. `puts` holds only uploads that succeeded.
 */
function recordFilesetLifecycle(
  opts: { uploadsFail?: boolean; putGate?: Promise<void>; deleteStatus?: number } = {}
) {
  const state = { failUploads: opts.uploadsFail ?? false };
  const posts: Body[] = [];
  const puts: string[] = [];
  const deletes: string[] = [];
  const live = new Set<string>();
  server.use(
    http.get(FILESETS_URL, ({ request }) => {
      const name = new URL(request.url).searchParams.get('filter[name]') ?? '';
      const data = live.has(name) ? [filesetRecord(name)] : [];
      return HttpResponse.json({
        data,
        pagination: {
          page: 1,
          page_size: 1,
          current_page_size: data.length,
          total_pages: 1,
          total_results: data.length,
        },
      });
    }),
    http.post(FILESETS_URL, async ({ request }) => {
      const body = (await request.json()) as Body;
      posts.push(body);
      live.add(body.name as string);
      return HttpResponse.json(filesetRecord(body.name as string));
    }),
    http.put(`${FILESETS_URL}/:name/-/*`, async ({ request }) => {
      await opts.putGate;
      if (state.failUploads) {
        return HttpResponse.json({ detail: 'boom' }, { status: 500 });
      }
      puts.push(decodeURIComponent(new URL(request.url).pathname.split('/-/')[1]));
      return new HttpResponse(null, { status: 200 });
    }),
    http.delete(`${FILESETS_URL}/:name`, ({ params }) => {
      const name = params.name as string;
      deletes.push(name);
      if (opts.deleteStatus) {
        return HttpResponse.json({ detail: 'nope' }, { status: opts.deleteStatus });
      }
      live.delete(name);
      return new HttpResponse(null, { status: 200 });
    })
  );
  return { posts, puts, deletes, state };
}

const noSecrets = () =>
  http.get(SECRETS_URL, () =>
    HttpResponse.json({
      data: [],
      pagination: {
        page: 1,
        page_size: 20,
        current_page_size: 0,
        total_pages: 1,
        total_results: 0,
      },
    })
  );

// Hosts the panel like a page would, so tests can close and reopen it.
function Host({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (f: FilesetOutput) => void;
}) {
  const [open, setOpen] = useState(true);
  // Its own toast provider sits inside the router, so a toast may hold a router link.
  return (
    <MockToastProvider>
      <button onClick={() => setOpen(true)}>Open host panel</button>
      <CreateFilesetPanel
        open={open}
        workspace={WS}
        onClose={() => {
          onClose();
          setOpen(false);
        }}
        onCreated={onCreated}
      />
    </MockToastProvider>
  );
}

function setup() {
  const onClose = vi.fn();
  const onCreated = vi.fn();
  const user = userEvent.setup();
  render(<Host onClose={onClose} onCreated={onCreated} />);
  return { user, onClose, onCreated };
}

const field = (name: string) => screen.getByRole('textbox', { name });
const createButton = () => screen.getByRole('button', { name: 'Create Dataset' });

const openTab = (user: UserEvent, name: string) => user.click(screen.getByRole('tab', { name }));

async function paste(user: UserEvent, name: string, text: string) {
  const input = field(name);
  await user.clear(input);
  await user.click(input);
  await user.paste(text);
}

async function pickSecret(user: UserEvent, combobox: string, secret: string) {
  await user.click(await screen.findByRole('combobox', { name: combobox }));
  await user.click(await screen.findByRole('option', { name: secret }));
}

const makeFile = (relativePath: string, contents = 'x') => {
  const file = new File([contents], relativePath.split('/').pop() ?? relativePath);
  if (relativePath.includes('/')) {
    Object.defineProperty(file, 'webkitRelativePath', { value: relativePath });
  }
  return file;
};

const selectFiles = (testId: string, ...paths: string[]) =>
  fireEvent.change(screen.getByTestId(testId), {
    target: { files: paths.map((p) => makeFile(p)) },
  });

describe('CreateFilesetPanel', () => {
  beforeEach(() => {
    server.use(existingFilesets(filesetRecord('existing-generic', 'generic')));
  });

  it('validates an untouched HuggingFace tab, rejects bare ids, and times URL errors', async () => {
    const { posts } = recordRequests();
    const { user, onCreated } = setup();

    // Tab order and default tab (spec 2)
    const tabs = await screen.findAllByRole('tab');
    expect(tabs).toHaveLength(5);
    ['HuggingFace', 'NGC', 'GitHub', 'S3', 'Upload'].forEach((label, index) =>
      expect(tabs[index]).toHaveAccessibleName(label)
    );
    expect(screen.getByRole('tab', { name: 'HuggingFace' })).toHaveAttribute(
      'aria-selected',
      'true'
    );

    // Untouched: no errors, Create available (11.1 / 11.2)
    expect(screen.queryByText(NAME_REQUIRED)).not.toBeInTheDocument();
    expect(createButton()).toBeEnabled();

    // Submit untouched: both errors, no POST (spec 14)
    await user.click(createButton());
    expect(await screen.findByText(NAME_REQUIRED)).toBeInTheDocument();
    expect(screen.getByText(URL_ERRORS.hf)).toBeInTheDocument();

    // Bare owner/name and scheme-less URLs are rejected after blur
    await user.type(field('HuggingFace URL'), 'tatsu-lab/alpaca');
    await user.tab();
    expect(await screen.findByText(URL_ERRORS.invalidHf)).toBeInTheDocument();
    await user.clear(field('HuggingFace URL'));
    await user.type(field('HuggingFace URL'), 'huggingface.co/datasets/tatsu-lab/alpaca');
    await user.tab();
    expect(await screen.findByText(URL_ERRORS.invalidHf)).toBeInTheDocument();

    await user.click(createButton());
    expect(posts).toHaveLength(0);
    expect(onCreated).not.toHaveBeenCalled();
  });

  it('suppresses the URL error while typing but validates a paste immediately', async () => {
    const { user } = setup();
    const url = await screen.findByRole('textbox', { name: 'HuggingFace URL' });

    await user.type(url, 'tatsu-lab/alpaca');
    expect(screen.queryByText(URL_ERRORS.invalidHf)).not.toBeInTheDocument();
    await user.tab();
    expect(await screen.findByText(URL_ERRORS.invalidHf)).toBeInTheDocument();

    // Fresh draft path: a pasted invalid value errors without a blur
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await user.click(screen.getByRole('button', { name: 'Open host panel' }));
    await paste(user, 'HuggingFace URL', 'tatsu-lab/alpaca');
    expect(await screen.findByText(URL_ERRORS.invalidHf)).toBeInTheDocument();
  });

  it('infers from a pasted HF URL, handles wrong-tab links, revision reset, manual names, and submits', async () => {
    const { posts } = recordRequests();
    const { user, onCreated, onClose } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });

    // Paste infers the name (spec 14)
    await paste(user, 'HuggingFace URL', HF_URL);
    await waitFor(() => expect(field('Name')).toHaveValue('alpaca'));

    // GitHub URL pasted into HuggingFace: link switches tabs without copying the URL
    await paste(user, 'HuggingFace URL', GITHUB_URL);
    // The link is found by role; the sentence is read from the element containing it, so a hidden
    // duplicate of the message (which would double its text) is not tolerated.
    const switchLink = await waitFor(() => {
      const [match] = [
        ...screen.queryAllByRole('link', { name: 'GitHub' }),
        ...screen.queryAllByRole('button', { name: 'GitHub' }),
      ];
      expect(match).toBeDefined();
      return match;
    });
    const sentence = 'Trying to import from GitHub? Switch to GitHub tab.';
    expect(
      screen.queryAllByText(
        (_, element) =>
          Boolean(element?.contains(switchLink)) &&
          element?.textContent?.replace(/\s+/g, ' ').trim() === sentence
      ).length
    ).toBeGreaterThan(0);
    await user.click(switchLink);
    expect(screen.getByRole('tab', { name: 'GitHub' })).toHaveAttribute('aria-selected', 'true');
    expect(field('GitHub URL')).toHaveValue('');

    // Back to HuggingFace: the draft is preserved. A revision-specific URL, then the root URL.
    await openTab(user, 'HuggingFace');
    expect(field('HuggingFace URL')).toHaveValue(GITHUB_URL);
    await paste(user, 'HuggingFace URL', `${HF_URL}/tree/dev`);
    await paste(user, 'HuggingFace URL', HF_URL);

    // A manual name survives later URL changes (nameTouched)
    await user.clear(field('Name'));
    await user.type(field('Name'), 'zz-my-set');
    await paste(user, 'HuggingFace URL', `${HF_URL}/tree/dev`);
    await paste(user, 'HuggingFace URL', HF_URL);
    expect(field('Name')).toHaveValue('zz-my-set');

    // Advanced starts collapsed, yet its default is submitted
    expect(screen.queryByRole('textbox', { name: 'Endpoint' })).not.toBeInTheDocument();

    await user.click(createButton());
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(posts).toHaveLength(1);
    expect(posts[0]).toMatchObject({
      name: 'zz-my-set',
      purpose: 'dataset',
      storage: {
        type: 'huggingface',
        repo_id: 'tatsu-lab/alpaca',
        repo_type: 'dataset',
        revision: 'main', // not the stale `dev`
        endpoint: 'https://huggingface.co',
      },
    });
    expect(posts[0]).not.toHaveProperty('cache');
    expect(JSON.stringify(posts[0])).not.toMatch(/hf_ref|token_secret/);
    expect(onCreated).toHaveBeenCalledWith(expect.objectContaining({ name: 'zz-my-set' }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it('shows the exact name errors on blur, flags duplicates across purposes, and gates Create', async () => {
    const { user } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });
    await paste(user, 'HuggingFace URL', HF_URL);

    const cases: [string, string][] = [
      ['a', 'Names must be at least 2 characters'],
      ['1data', 'Names must start with a lowercase letter'],
      ['Data', 'Names must start with a lowercase letter'],
      ['data--train', "Names can't contain two hyphens in a row"],
      ['data-', "Names can't end with a hyphen"],
      ['a'.repeat(64), 'Names must be 63 characters or fewer'],
    ];
    for (const [name, message] of cases) {
      await user.clear(field('Name'));
      await user.type(field('Name'), name);
      await user.tab(); // blur displays the error
      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(createButton()).toBeDisabled(); // manually edited and invalid
    }

    // Duplicate of a generic-purpose fileset in the same workspace
    await user.clear(field('Name'));
    await user.type(field('Name'), 'existing-generic');
    await user.tab();
    expect(
      await screen.findByText(`A Dataset named existing-generic already exists in ${WS}`)
    ).toBeInTheDocument();
    expect(createButton()).toBeDisabled();

    await user.clear(field('Name'));
    await user.type(field('Name'), 'fresh-name');
    await waitFor(() => expect(createButton()).toBeEnabled());
  });

  it('preserves drafts across tabs, validates only the active tab, and submits NGC with its secret', async () => {
    const { posts } = recordRequests();
    const { user, onCreated } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });

    await user.type(field('Description'), 'hf draft description');
    await openTab(user, 'NGC');

    // NGC URL without a team: NGC URL error, no POST (HuggingFace is incomplete but irrelevant)
    await paste(
      user,
      'NGC Catalog URL',
      'https://catalog.ngc.nvidia.com/orgs/nvidia/resources/example'
    );
    await user.click(createButton());
    expect(await screen.findByText(URL_ERRORS.ngc)).toBeInTheDocument();
    expect(screen.queryByText(URL_ERRORS.hf)).not.toBeInTheDocument();
    expect(posts).toHaveLength(0);

    // Drafts survive switching away and back
    await openTab(user, 'HuggingFace');
    expect(field('Description')).toHaveValue('hf draft description');
    await openTab(user, 'NGC');

    // Valid URL: name inferred, secret required
    await paste(user, 'NGC Catalog URL', NGC_URL);
    await waitFor(() => expect(field('Name')).toHaveValue('nemotron-personas-dataset-en-us'));
    await user.click(createButton());
    expect(await screen.findByText('Select api key secret to continue.')).toBeInTheDocument();
    expect(posts).toHaveLength(0);

    await pickSecret(user, 'API key secret', 'huggingface-token');
    await user.click(createButton());
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(posts[0]).toMatchObject({
      name: 'nemotron-personas-dataset-en-us',
      description: '',
      purpose: 'dataset',
      storage: {
        type: 'ngc',
        org: 'nvidia',
        team: 'nemotron-personas',
        target: 'nemotron-personas-dataset-en_us',
        target_type: 'resource',
        version: '0.0.2',
        api_key_secret: 'huggingface-token',
        host: 'https://api.ngc.nvidia.com',
      },
    });
    expect(posts[0]).not.toHaveProperty('cache');
  });

  it('requires both S3 secrets, has no SDK-auth checkbox, and submits secret refs with use_sdk_auth false', async () => {
    const { posts } = recordRequests();
    const { user, onCreated } = setup();
    await openTab(user, 'S3');

    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Endpoint URL' })).not.toBeInTheDocument(); // Advanced collapsed

    await paste(user, 'Location', 's3://my-bucket/data/train/');
    await waitFor(() => expect(field('Name')).toHaveValue('train'));
    await user.click(createButton());
    expect(await screen.findByText('Select access key id secret to continue.')).toBeInTheDocument();
    expect(screen.getByText('Select secret access key secret to continue.')).toBeInTheDocument();
    expect(posts).toHaveLength(0);

    await pickSecret(user, 'Access key ID secret', 'openai-api-key');
    await pickSecret(user, 'Secret access key secret', 'anthropic-api-key');
    await user.click(createButton());
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(posts[0]).toMatchObject({
      name: 'train',
      purpose: 'dataset',
      storage: {
        type: 's3',
        bucket: 'my-bucket',
        prefix: 'data/train',
        use_sdk_auth: false,
        access_key_id_secret: 'openai-api-key',
        secret_access_key_secret: 'anthropic-api-key',
      },
    });
  });

  it('disables a required secret selector when the workspace has no secrets', async () => {
    server.use(noSecrets());
    const { posts } = recordRequests();
    const { user } = setup();
    await openTab(user, 'NGC');
    await paste(user, 'NGC Catalog URL', NGC_URL);

    const selector = await screen.findByRole('combobox', { name: 'API key secret' });
    await waitFor(() => expect(selector).toBeDisabled());
    expect(screen.getByText('No secrets available')).toBeInTheDocument();
    expect(screen.getByText(/Create one with .*nemo secrets create <name>/)).toBeInTheDocument();

    await user.click(createButton());
    expect(
      await screen.findByText('Create a secret in this workspace, then select it to continue.')
    ).toBeInTheDocument();
    expect(posts).toHaveLength(0);
  });

  it('creates a public GitHub dataset without a token, showing Creating… while pending', async () => {
    const { posts } = recordRequests();
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(FILESETS_URL, async ({ request }) => {
        const body = (await request.json()) as Body;
        posts.push(body);
        await gate;
        return HttpResponse.json(filesetRecord(body.name as string));
      })
    );
    const { user, onCreated } = setup();
    await openTab(user, 'GitHub');
    await paste(user, 'GitHub URL', GITHUB_URL);
    await waitFor(() => expect(field('Name')).toHaveValue('stanford-alpaca'));

    await user.click(createButton());
    expect(await screen.findByRole('button', { name: 'Creating…' })).toBeDisabled();
    expect(onCreated).not.toHaveBeenCalled();
    release();
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(posts).toHaveLength(1);
    expect(posts[0]).toMatchObject({
      name: 'stanford-alpaca',
      purpose: 'dataset',
      storage: {
        type: 'github',
        owner: 'tatsu-lab',
        repo: 'stanford_alpaca',
        revision: 'HEAD',
        api_base_url: 'https://api.github.com',
      },
    });
    expect(posts[0].storage).not.toHaveProperty('token_secret');
    expect(posts[0]).not.toHaveProperty('cache');
  });

  it('validates Upload selection, preserves folder paths, omits storage and uploads to relative paths', async () => {
    const { posts, puts } = recordRequests();
    const { user, onCreated } = setup();
    await openTab(user, 'Upload');

    expect(screen.getByText(/platform default storage/i)).toBeInTheDocument();
    await user.click(createButton());
    expect(
      await screen.findByText('Choose at least one file or a folder to upload.')
    ).toBeInTheDocument();
    expect(posts).toHaveLength(0);

    // A loose file with an invalid inferred name errors immediately (no blur), then a valid one infers
    selectFiles('create-fileset-files-input', '1data.jsonl');
    expect(await screen.findByText('Names must start with a lowercase letter')).toBeInTheDocument();
    selectFiles('create-fileset-files-input', 'data.final.jsonl');
    await waitFor(() => expect(field('Name')).toHaveValue('data.final'));

    // Folder selection: nested paths kept, folder name wins, and the pickers stay available
    selectFiles(
      'create-fileset-folder-input',
      'my-data/train/a.jsonl',
      'my-data/b.jsonl',
      'my-data/train/deep/c.jsonl'
    );
    await waitFor(() => expect(field('Name')).toHaveValue('my-data'));
    expect(screen.getByText(/3 files/)).toBeInTheDocument();
    expect(screen.getByText(/my-data\/train\/a\.jsonl/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Choose files' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Choose folder' })).toBeEnabled();

    // Loose files picked after a folder are added beside it; the folder still names the dataset
    selectFiles('create-fileset-files-input', 'notes.txt');
    expect(await screen.findByRole('button', { name: 'Remove notes.txt' })).toBeInTheDocument();
    expect(screen.getByText(/my-data\/train\/a\.jsonl/)).toBeInTheDocument();
    expect(field('Name')).toHaveValue('my-data');

    // Picking the same folder again replaces that folder's earlier selection
    selectFiles('create-fileset-folder-input', 'my-data/b.jsonl', 'my-data/train/z.jsonl');
    expect(await screen.findByText(/my-data\/train\/z\.jsonl/)).toBeInTheDocument();
    expect(screen.queryByText(/my-data\/train\/a\.jsonl/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Remove notes.txt' })).toBeInTheDocument();

    await user.click(createButton());
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(posts).toHaveLength(1);
    expect(posts[0]).toMatchObject({ name: 'my-data', purpose: 'dataset' });
    expect(posts[0]).not.toHaveProperty('storage');
    expect(posts[0]).not.toHaveProperty('cache');
    expect([...puts].sort()).toEqual(['my-data/b.jsonl', 'my-data/train/z.jsonl', 'notes.txt']);
  });

  it('keeps the panel on outside clicks, and Cancel then reopen clears every draft', async () => {
    const { user, onClose } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });

    await paste(user, 'HuggingFace URL', HF_URL);
    await user.type(field('Description'), 'discard me');
    await openTab(user, 'S3');
    await paste(user, 'Location', 's3://my-bucket/data');

    await user.click(document.body); // outside click
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole('tab', { name: 'S3' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onClose).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole('tab', { name: 'S3' })).not.toBeInTheDocument());

    await user.click(screen.getByRole('button', { name: 'Open host panel' }));
    expect(await screen.findByRole('tab', { name: 'HuggingFace' })).toHaveAttribute(
      'aria-selected',
      'true'
    );
    expect(field('HuggingFace URL')).toHaveValue('');
    expect(field('Name')).toHaveValue('');
    expect(field('Description')).toHaveValue('');
    await openTab(user, 'S3');
    expect(field('Location')).toHaveValue('');
  });

  it('shows a 409 from create as the name error and keeps the panel open', async () => {
    server.use(
      http.post(FILESETS_URL, () =>
        HttpResponse.json({ detail: 'Fileset already exists' }, { status: 409 })
      )
    );
    const { user, onCreated, onClose } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });
    await paste(user, 'HuggingFace URL', HF_URL);
    await waitFor(() => expect(field('Name')).toHaveValue('alpaca'));

    await user.click(createButton());
    expect(
      await screen.findByText(`A Dataset named alpaca already exists in ${WS}`)
    ).toBeInTheDocument();
    expect(onCreated).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(within(document.body).getByRole('tab', { name: 'HuggingFace' })).toBeInTheDocument();
  });

  it('lets Create finish after the panel closes: a toast link replaces onCreated', async () => {
    recordRequests();
    const { user, onCreated } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });

    // Finishing while the panel is open: onCreated runs and no toast link is shown
    await paste(user, 'HuggingFace URL', HF_URL);
    await waitFor(() => expect(field('Name')).toHaveValue('alpaca'));
    await user.click(createButton());
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('mock-toast-success')).not.toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();

    // Cancel while the request is in flight; the request is allowed to finish
    await user.click(screen.getByRole('button', { name: 'Open host panel' }));
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(FILESETS_URL, async ({ request }) => {
        const body = (await request.json()) as Body;
        await gate;
        return HttpResponse.json(filesetRecord(body.name as string));
      })
    );
    await paste(user, 'HuggingFace URL', 'https://huggingface.co/datasets/tatsu-lab/other');
    await waitFor(() => expect(field('Name')).toHaveValue('other'));
    await user.click(createButton());
    expect(await screen.findByRole('button', { name: 'Creating…' })).toBeDisabled();
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('tab', { name: 'HuggingFace' })).toBeNull());

    release();
    const toast = await screen.findByTestId('mock-toast-success');
    expect(toast).toHaveTextContent('other');
    expect(within(toast).getByRole('link')).toHaveAttribute(
      'href',
      getDatasetDetailRoute(WS, 'other')
    );
    expect(onCreated).toHaveBeenCalledTimes(1); // the closed panel's creation is not reported
  });

  it('rolls back a failed upload, keeps the form, and retries by creating the fileset again', async () => {
    const { posts, puts, deletes, state } = recordFilesetLifecycle({ uploadsFail: true });
    const { user, onCreated, onClose } = setup();
    await openTab(user, 'Upload');
    selectFiles('create-fileset-folder-input', 'my-data/a.jsonl', 'my-data/b.jsonl');
    await waitFor(() => expect(field('Name')).toHaveValue('my-data'));
    await user.type(field('Description'), 'first');

    await user.click(createButton());
    expect(await screen.findByTestId('mock-toast-error')).toBeInTheDocument();
    // The half-created fileset is deleted, and the panel keeps the whole form
    await waitFor(() => expect(deletes).toEqual(['my-data']));
    expect(onCreated).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(field('Name')).toHaveValue('my-data');
    expect(field('Description')).toHaveValue('first');
    expect(screen.getByText(/my-data\/a\.jsonl/)).toBeInTheDocument();
    expect(posts).toHaveLength(1);
    await waitFor(() => expect(createButton()).toBeEnabled());

    // Retry under a new name and description: a new fileset is created and every file is uploaded
    state.failUploads = false;
    await user.clear(field('Name'));
    await user.type(field('Name'), 'my-data-2');
    await user.type(field('Description'), ' retry');
    await waitFor(() => expect(createButton()).toBeEnabled());
    await user.click(createButton());
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(posts).toHaveLength(2);
    expect(posts[1]).toMatchObject({ name: 'my-data-2', description: 'first retry' });
    expect([...puts].sort()).toEqual(['my-data/a.jsonl', 'my-data/b.jsonl']);
    expect(deletes).toEqual(['my-data']); // no orphan, and nothing else deleted
  });

  it('says the dataset may still exist when the rollback delete fails, and keeps the form', async () => {
    const { deletes } = recordFilesetLifecycle({ uploadsFail: true, deleteStatus: 500 });
    const { user, onCreated, onClose } = setup();
    await openTab(user, 'Upload');
    selectFiles('create-fileset-folder-input', 'my-data/a.jsonl', 'my-data/b.jsonl');
    await waitFor(() => expect(field('Name')).toHaveValue('my-data'));

    await user.click(createButton());
    await waitFor(() => expect(deletes).toEqual(['my-data']));
    // Contract: one error toast naming the dataset and containing "may still exist"
    await waitFor(() => {
      const text = screen
        .getAllByTestId('mock-toast-error')
        .map((toast) => toast.textContent)
        .join(' ');
      expect(text).toMatch(/^(?=.*my-data)(?=.*may still exist)/);
    });
    expect(onCreated).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(field('Name')).toHaveValue('my-data');
    expect(screen.getByText(/my-data\/a\.jsonl/)).toBeInTheDocument();
    await waitFor(() => expect(createButton()).toBeEnabled());
  });

  it('still rolls back and reports when the upload fails after the panel was closed', async () => {
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const { posts, deletes } = recordFilesetLifecycle({ uploadsFail: true, putGate: gate });
    const { user, onCreated } = setup();
    await openTab(user, 'Upload');
    selectFiles('create-fileset-folder-input', 'my-data/a.jsonl', 'my-data/b.jsonl');
    await waitFor(() => expect(field('Name')).toHaveValue('my-data'));

    await user.click(createButton());
    expect(await screen.findByRole('button', { name: 'Creating…' })).toBeDisabled();
    await waitFor(() => expect(posts).toHaveLength(1)); // created; the uploads are held open
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('tab', { name: 'Upload' })).toBeNull());

    release();
    await waitFor(() => expect(deletes).toEqual(['my-data']));
    expect(await screen.findByTestId('mock-toast-error')).toBeInTheDocument();
    expect(screen.queryByTestId('mock-toast-success')).not.toBeInTheDocument();
    expect(onCreated).not.toHaveBeenCalled();
  });

  it('keeps rejected-submit errors and per-tab interaction flags across tab switches', async () => {
    const { user } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });

    // HuggingFace: a blurred invalid URL sets that draft's own flag
    await user.type(field('HuggingFace URL'), 'tatsu-lab/alpaca');
    await user.tab();
    expect(await screen.findByText(URL_ERRORS.invalidHf)).toBeInTheDocument();

    // S3 is an independent draft: it shows nothing, and HuggingFace is unchanged on return
    await openTab(user, 'S3');
    expect(screen.queryByText('Enter an s3:// URI or an S3 console URL')).not.toBeInTheDocument();
    expect(screen.queryByText(URL_ERRORS.invalidHf)).not.toBeInTheDocument();
    await openTab(user, 'HuggingFace');
    expect(screen.getByText(URL_ERRORS.invalidHf)).toBeInTheDocument();

    // A rejected submit shows all errors; the shared flag survives leaving and returning
    await user.clear(field('HuggingFace URL'));
    await user.click(createButton());
    expect(await screen.findByText(NAME_REQUIRED)).toBeInTheDocument();
    expect(screen.getByText(URL_ERRORS.hf)).toBeInTheDocument();
    await openTab(user, 'NGC');
    await openTab(user, 'HuggingFace');
    expect(screen.getByText(NAME_REQUIRED)).toBeInTheDocument();
    expect(screen.getByText(URL_ERRORS.hf)).toBeInTheDocument();
  });

  it('resets derived fields on a URL edit but keeps secret, description and a manual name', async () => {
    const { posts } = recordRequests();
    const { user, onCreated } = setup();
    await openTab(user, 'GitHub');
    await user.type(field('Description'), 'keep me');
    await paste(user, 'GitHub URL', `${GITHUB_URL}/tree/dev/data/train`);
    await waitFor(() => expect(field('Name')).toHaveValue('stanford-alpaca'));
    await user.clear(field('Name'));
    await user.type(field('Name'), 'my-set');
    await pickSecret(user, 'Token secret', 'huggingface-token');

    // Replace the whole URL in one paste, so no empty intermediate value resets anything
    await user.tripleClick(field('GitHub URL'));
    await user.paste(GITHUB_URL);
    expect(field('GitHub URL')).toHaveValue(GITHUB_URL);

    await user.click(createButton());
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(posts[0]).toMatchObject({
      name: 'my-set',
      description: 'keep me',
      storage: {
        type: 'github',
        owner: 'tatsu-lab',
        repo: 'stanford_alpaca',
        revision: 'HEAD',
        token_secret: 'huggingface-token',
      },
    });
    expect(posts[0].storage).not.toHaveProperty('path');
  });

  describe('HuggingFace card description', () => {
    // Keyed by resource/owner/repo@revision.
    const cards: Record<string, { description: string; gated?: string }> = {
      'datasets/tatsu-lab/alpaca@main': {
        description: 'Instruction-following data from text-davinci-003.',
      },
      'datasets/tatsu-lab/alpaca@dev': { description: 'The dev branch card.' },
      'models/meta-llama/gated-model@main': { description: 'Gated card.', gated: 'manual' },
    };
    const alpacaCard = cards['datasets/tatsu-lab/alpaca@main'].description;

    let cardRequests: string[] = [];

    beforeEach(() => {
      cardRequests = [];
      server.use(
        http.get(
          'https://huggingface.co/api/:resource/:owner/:repo/revision/:revision',
          ({ params }) => {
            cardRequests.push(`${params.owner}/${params.repo}@${params.revision}`);
            const card =
              cards[`${params.resource}/${params.owner}/${params.repo}@${params.revision}`];
            return card
              ? HttpResponse.json({
                  cardData: { description: card.description },
                  gated: card.gated ?? false,
                })
              : new HttpResponse(null, { status: 404 });
          }
        )
      );
    });

    it('fills in the description from a public card and sends it', async () => {
      const { posts } = recordRequests();
      const { user, onCreated } = setup();
      await paste(user, 'HuggingFace URL', HF_URL);

      await waitFor(() => expect(field('Description')).toHaveValue(alpacaCard));
      await user.click(createButton());
      await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
      expect(posts[0]).toMatchObject({ description: alpacaCard });
    });

    it('keeps a description the user typed over the card, and stops looking cards up', async () => {
      const { posts } = recordRequests();
      const { user, onCreated } = setup();
      await paste(user, 'HuggingFace URL', HF_URL);
      await waitFor(() => expect(field('Description')).toHaveValue(alpacaCard));

      await user.clear(field('Description'));
      await user.type(field('Description'), 'my words');
      await paste(user, 'HuggingFace URL', `${HF_URL}/tree/dev`);
      await waitFor(() => expect(field('Name')).toHaveValue('alpaca'));

      expect(field('Description')).toHaveValue('my words');
      expect(cardRequests).toEqual(['tatsu-lab/alpaca@main']);
      await user.click(createButton());
      await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
      expect(posts[0]).toMatchObject({ description: 'my words' });
    });

    it('clears a filled-in description when the URL moves to a repo without one', async () => {
      const { user } = setup();
      await paste(user, 'HuggingFace URL', HF_URL);
      await waitFor(() => expect(field('Description')).toHaveValue(alpacaCard));

      await paste(user, 'HuggingFace URL', 'https://huggingface.co/datasets/private/repo');

      await waitFor(() => expect(field('Name')).toHaveValue('repo'));
      expect(field('Description')).toHaveValue('');
    });

    it('reads the card of the revision in the URL', async () => {
      const { user } = setup();
      await paste(user, 'HuggingFace URL', `${HF_URL}/tree/dev`);

      await waitFor(() => expect(field('Description')).toHaveValue('The dev branch card.'));
      expect(cardRequests).toEqual(['tatsu-lab/alpaca@dev']);
    });

    it('drops a filled-in description when the endpoint points away from the public hub', async () => {
      const { user } = setup();
      await paste(user, 'HuggingFace URL', HF_URL);
      await waitFor(() => expect(field('Description')).toHaveValue(alpacaCard));

      await user.click(screen.getByText('Advanced'));
      await user.type(
        await screen.findByRole('textbox', { name: 'Endpoint' }),
        'https://hf-mirror.example.com'
      );

      expect(field('Description')).toHaveValue('');
      expect(cardRequests).toEqual(['tatsu-lab/alpaca@main']);
    });

    it('leaves the description empty for a gated repo', async () => {
      const { user } = setup();
      await paste(user, 'HuggingFace URL', 'https://huggingface.co/meta-llama/gated-model');

      await waitFor(() => expect(cardRequests).toEqual(['meta-llama/gated-model@main']));
      await waitFor(() => expect(field('Name')).toHaveValue('gated-model'));
      expect(field('Description')).toHaveValue('');
    });
  });

  it('keeps the name after every file is removed and then requires a file', async () => {
    const { posts } = recordRequests();
    const { user } = setup();
    await openTab(user, 'Upload');
    selectFiles('create-fileset-files-input', 'data.final.jsonl');
    await waitFor(() => expect(field('Name')).toHaveValue('data.final'));

    await user.click(screen.getByRole('button', { name: 'Remove data.final.jsonl' }));
    expect(field('Name')).toHaveValue('data.final');
    await user.click(createButton());
    expect(
      await screen.findByText('Choose at least one file or a folder to upload.')
    ).toBeInTheDocument();
    expect(posts).toHaveLength(0);
  });

  it('reports a failed secrets lookup as a load error, not as an empty workspace', async () => {
    server.use(http.get(SECRETS_URL, () => HttpResponse.json({ detail: 'boom' }, { status: 500 })));
    const { posts } = recordRequests();
    const { user } = setup();
    await openTab(user, 'NGC');
    await paste(user, 'NGC Catalog URL', NGC_URL);

    // Contract: the message matches this regex
    expect(
      await screen.findByText(/couldn't load|failed to load|unable to load/i)
    ).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'API key secret' })).toBeDisabled();
    expect(screen.queryByText('No secrets available')).not.toBeInTheDocument();
    expect(screen.queryByText(/nemo secrets create/)).not.toBeInTheDocument();

    await user.click(createButton());
    expect(await screen.findByText('Select api key secret to continue.')).toBeInTheDocument();
    expect(
      screen.queryByText('Create a secret in this workspace, then select it to continue.')
    ).not.toBeInTheDocument();
    expect(posts).toHaveLength(0);
  });

  it('flags only the URL, not the empty Name, when a pasted URL yields no name', async () => {
    const { user } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });

    // A GitHub URL pasted into HuggingFace: the wrong-tab message, and nothing about the name
    await paste(user, 'HuggingFace URL', GITHUB_URL);
    expect(await screen.findByRole('button', { name: 'GitHub' })).toBeInTheDocument();
    expect(field('Name')).toHaveValue('');
    expect(screen.queryByText(NAME_REQUIRED)).not.toBeInTheDocument();
    await user.tab(); // blur
    expect(screen.queryByText(NAME_REQUIRED)).not.toBeInTheDocument();

    // An incomplete HuggingFace URL, pasted and then blurred: the URL error only
    await paste(user, 'HuggingFace URL', 'https://huggingface.co/datasets/tatsu-lab');
    expect(await screen.findByText(URL_ERRORS.hf)).toBeInTheDocument();
    expect(screen.queryByText(NAME_REQUIRED)).not.toBeInTheDocument();
    await user.tab();
    expect(screen.getByText(URL_ERRORS.hf)).toBeInTheDocument();
    expect(screen.queryByText(NAME_REQUIRED)).not.toBeInTheDocument();

    // Typed rather than pasted: the same on blur
    await user.clear(field('HuggingFace URL'));
    await user.type(field('HuggingFace URL'), 'https://huggingface.co/datasets/tatsu-lab');
    await user.tab();
    expect(await screen.findByText(URL_ERRORS.hf)).toBeInTheDocument();
    expect(screen.queryByText(NAME_REQUIRED)).not.toBeInTheDocument();

    // Submit still reports everything, including the empty name
    await user.click(createButton());
    expect(await screen.findByText(NAME_REQUIRED)).toBeInTheDocument();
  });

  it('shows a name error for a pasted URL only when its inferred name is nonempty and invalid', async () => {
    const { user } = setup();
    await screen.findByRole('tab', { name: 'HuggingFace' });

    await paste(user, 'HuggingFace URL', HF_URL);
    await waitFor(() => expect(field('Name')).toHaveValue('alpaca'));
    expect(screen.queryByText(/^Names |^Use lowercase|^Enter a name/)).not.toBeInTheDocument();

    // `3d-assets` is inferred but starts with a digit: flagged at once (spec 3.3, 11.1)
    await paste(user, 'HuggingFace URL', 'https://huggingface.co/datasets/o/3d-assets');
    await waitFor(() => expect(field('Name')).toHaveValue('3d-assets'));
    expect(await screen.findByText('Names must start with a lowercase letter')).toBeInTheDocument();
  });

  it('locks the Upload selection while Create is pending and unlocks it when Create fails', async () => {
    const { puts } = recordRequests();
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(FILESETS_URL, async () => {
        await gate;
        return HttpResponse.json({ detail: 'boom' }, { status: 500 });
      })
    );
    const { user, onCreated } = setup();
    await openTab(user, 'Upload');
    selectFiles('create-fileset-folder-input', 'my-data/a.jsonl', 'my-data/train/b.jsonl');
    selectFiles('create-fileset-files-input', 'notes.txt');
    await waitFor(() => expect(field('Name')).toHaveValue('my-data'));

    await user.click(createButton());
    expect(await screen.findByRole('button', { name: 'Creating…' })).toBeDisabled();

    // Every way to change the selection is disabled while the request is in flight
    expect(screen.getByRole('button', { name: 'Choose files' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Choose folder' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Remove notes.txt' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Remove folder my-data' })).toBeDisabled();

    // ...and a change event that still reaches a picker must not alter the draft
    selectFiles('create-fileset-folder-input', 'other/x.jsonl');
    selectFiles('create-fileset-files-input', 'loose2.txt');
    expect(screen.getByRole('button', { name: 'Remove notes.txt' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Remove loose2.txt' })).not.toBeInTheDocument();
    expect(screen.getByText(/my-data\/a\.jsonl/)).toBeInTheDocument();
    expect(screen.queryByText(/other\/x\.jsonl/)).not.toBeInTheDocument();

    // The create fails: the panel stays open, the controls come back and the selection is intact
    release();
    expect(await screen.findByTestId('mock-toast-error')).toBeInTheDocument();
    expect(onCreated).not.toHaveBeenCalled();
    await waitFor(() => expect(createButton()).toBeEnabled());
    expect(screen.getByRole('button', { name: 'Choose files' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Choose folder' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Remove notes.txt' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Remove folder my-data' })).toBeEnabled();
    expect(field('Name')).toHaveValue('my-data');

    // A retry uploads exactly the original selection
    server.use(
      http.post(FILESETS_URL, async ({ request }) => {
        const body = (await request.json()) as Body;
        return HttpResponse.json(filesetRecord(body.name as string));
      })
    );
    await user.click(createButton());
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect([...puts].sort()).toEqual(['my-data/a.jsonl', 'my-data/train/b.jsonl', 'notes.txt']);
  });
});
