// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { SampleRow } from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import { FilesetFieldMapping } from '@nemo/common/src/components/FilesetPicker/FilesetFieldMapping';
import { FilesetValidationChecks } from '@nemo/common/src/components/FilesetPicker/FilesetValidationChecks';
import {
  useFieldMapping,
  type UseFieldMappingOptions,
} from '@nemo/common/src/components/FilesetPicker/useFieldMapping';
import { useFilesetValidation } from '@nemo/common/src/components/FilesetPicker/useFilesetValidation';
import type { FilesetValidationCheck } from '@nemo/common/src/components/FilesetPicker/validationTypes';
import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const FILESET: FilesetOutput = {
  id: 'default/eval-data',
  name: 'eval-data',
  workspace: 'default',
  description: '',
  purpose: 'dataset',
  storage: { type: 'local', path: 'eval-data' },
  metadata: {},
  custom_fields: {},
  project: 'default',
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
};

const file = (path: string): FilesetFileOutput => ({
  path,
  size: 2048,
  file_ref: path,
  file_url: path,
});

const FILE_A = file('a.csv');
const FILE_B = file('b.csv');
const FILES = [FILE_A, FILE_B];

const REQUIRED_COLUMNS = ['input', 'reference'];

const columnCheck = (column: string, rule: string): FilesetValidationCheck => ({
  id: `${column}-col`,
  column,
  rule,
  remedy: `Add or map ${column === 'input' ? 'an' : 'a'} ${column} column.`,
  run: ({ rows, resolveColumn }) => rows.every((row) => (resolveColumn(column) ?? '') in row),
});

const CHECKS = [
  columnCheck('input', 'Has an input column'),
  columnCheck('reference', 'Has a reference column'),
];

type ReadSampleRows = UseFieldMappingOptions['readSampleRows'];
type Sources = Record<string, readonly SampleRow[] | Promise<readonly SampleRow[]>>;

interface HarnessProps {
  file?: FilesetFileOutput;
  readSampleRows: ReadSampleRows;
}

/** What a form wires together: the mapping hook, the validation hook, the section and the checks. */
const Harness = ({ file: chosen, readSampleRows }: HarnessProps) => {
  const fieldMapping = useFieldMapping({
    requiredColumns: REQUIRED_COLUMNS,
    fileset: FILESET,
    file: chosen,
    readSampleRows,
  });
  const validation = useFilesetValidation({
    checks: CHECKS,
    fileset: FILESET,
    files: FILES,
    file: chosen,
    rows: fieldMapping.rows,
    mapping: fieldMapping.mapping,
  });
  return (
    <>
      <FilesetFieldMapping
        active={fieldMapping.active}
        title="Field mapping"
        helpText="input holds the prompt and reference the answer to score against."
        requiredColumns={REQUIRED_COLUMNS}
        columns={fieldMapping.columns}
        rows={fieldMapping.rows}
        isLoadingRows={fieldMapping.isLoadingRows}
        mapping={fieldMapping.mapping}
        onChange={fieldMapping.setColumn}
      />
      <FilesetValidationChecks status={validation.status} results={validation.results} />
      <p data-testid="is-valid">{String(validation.isValid)}</p>
      <p data-testid="mapping">{JSON.stringify(fieldMapping.mapping)}</p>
    </>
  );
};

const renderFlow = (sources: Sources, chosen?: FilesetFileOutput) => {
  const readSampleRows = vi.fn<ReadSampleRows>(async (path) => sources[path] ?? []);
  const view = render(<Harness file={chosen} readSampleRows={readSampleRows} />);
  return {
    readSampleRows,
    user: userEvent.setup(),
    choose: (next?: FilesetFileOutput) =>
      view.rerender(<Harness file={next} readSampleRows={readSampleRows} />),
  };
};

const field = (requiredColumn: string) =>
  screen.getByRole('combobox', { name: `Source column for ${requiredColumn}` });

const optionFor = (requiredColumn: string, column: string) =>
  within(screen.getByRole('listbox', { name: `Source column for ${requiredColumn}` })).getByRole(
    'option',
    { name: new RegExp(`^dataset\\.${column}(?!\\w)`) }
  );

const mapColumn = async (
  user: ReturnType<typeof userEvent.setup>,
  requiredColumn: string,
  column: string
) => {
  await user.click(field(requiredColumn));
  await user.click(optionFor(requiredColumn, column));
};

const mapping = () => JSON.parse(screen.getByTestId('mapping').textContent ?? 'null') as unknown;

const PROMPT_COMPLETION: SampleRow[] = [{ prompt: 'What is 2 + 2?', completion: '4' }];

describe('field mapping flow', () => {
  it('maps the file columns one field at a time until every check passes', async () => {
    const { user } = renderFlow({ 'a.csv': PROMPT_COMPLETION }, FILE_A);

    const title = await screen.findByText('Field mapping');
    expect(title.compareDocumentPosition(screen.getByText('Validation checks'))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING
    );
    expect(await screen.findByText('2 checks need mapping')).toBeInTheDocument();
    expect(field('input')).toHaveTextContent('Select a column');
    expect(field('reference')).toHaveTextContent('Select a column');
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');
    expect(mapping()).toEqual({});

    await mapColumn(user, 'input', 'prompt');

    expect(await screen.findByText('1 check needs mapping')).toBeInTheDocument();
    expect(screen.getByText('1 check passed')).toBeInTheDocument();
    expect(field('input')).toHaveTextContent('dataset.prompt');
    expect(field('reference')).toHaveTextContent('Select a column');
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');

    await mapColumn(user, 'reference', 'completion');

    expect(await screen.findByText('2 checks passed')).toBeInTheDocument();
    expect(screen.queryByText(/needs? mapping/)).not.toBeInTheDocument();
    expect(screen.getByTestId('is-valid')).toHaveTextContent('true');
    expect(screen.getByText('Field mapping')).toBeInTheDocument();
    expect(field('input')).toHaveTextContent('dataset.prompt');
    expect(field('reference')).toHaveTextContent('dataset.completion');
    expect(mapping()).toEqual({ input: 'prompt', reference: 'completion' });
  });

  it('selects the identically named column without a click and asks only for the rest', async () => {
    renderFlow({ 'a.csv': [{ input: 'What is 2 + 2?', completion: '4' }] }, FILE_A);

    expect(await screen.findByText('1 check needs mapping')).toBeInTheDocument();
    expect(screen.getByText('1 check passed')).toBeInTheDocument();
    expect(field('input')).toHaveTextContent('dataset.input');
    expect(field('reference')).toHaveTextContent('Select a column');
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');
    expect(mapping()).toEqual({ input: 'input' });
  });

  it('shows nothing from the old file while the new file loads, then offers the new columns', async () => {
    const next = Promise.withResolvers<readonly SampleRow[]>();
    const { user, choose } = renderFlow(
      { 'a.csv': PROMPT_COMPLETION, 'b.csv': next.promise },
      FILE_A
    );
    await screen.findByText('2 checks need mapping');
    await mapColumn(user, 'input', 'prompt');
    await mapColumn(user, 'reference', 'completion');
    await screen.findByText('2 checks passed');
    expect(screen.getByTestId('is-valid')).toHaveTextContent('true');

    choose(FILE_B);

    expect(screen.getByText('Field mapping')).toBeInTheDocument();
    expect(field('input')).toHaveTextContent('Select a column');
    expect(field('reference')).toHaveTextContent('Select a column');
    expect(screen.queryByText(/dataset\.(prompt|completion)/)).not.toBeInTheDocument();
    expect(mapping()).toEqual({});
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');
    expect(screen.queryByText(/checks? passed/)).not.toBeInTheDocument();

    next.resolve([{ question: 'What is 3 + 3?', answer: '6' }]);

    expect(await screen.findByText('2 checks need mapping')).toBeInTheDocument();
    await user.click(field('input'));
    const options = within(screen.getByRole('listbox', { name: 'Source column for input' }))
      .getAllByRole('option')
      .map((option) => option.getAttribute('value'));
    expect(options).toEqual(['question', 'answer']);
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');
  });

  it('shows no section and lists the checks as not checked yet while no file is chosen', async () => {
    const { readSampleRows } = renderFlow({ 'a.csv': PROMPT_COMPLETION });

    expect(await screen.findByText('2 checks not checked yet')).toBeInTheDocument();
    expect(screen.queryByText('Field mapping')).not.toBeInTheDocument();
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');
    expect(readSampleRows).not.toHaveBeenCalled();
  });

  it('forgets earlier choices when the same file is deselected and chosen again', async () => {
    const { user, choose, readSampleRows } = renderFlow({ 'a.csv': PROMPT_COMPLETION }, FILE_A);
    await screen.findByText('2 checks need mapping');
    await mapColumn(user, 'input', 'prompt');
    await screen.findByText('1 check needs mapping');
    expect(readSampleRows).toHaveBeenCalledTimes(1);

    choose(undefined);

    expect(screen.queryByText('Field mapping')).not.toBeInTheDocument();
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
    expect(await screen.findByText('2 checks not checked yet')).toBeInTheDocument();

    choose(FILE_A);

    expect(await screen.findByText('Field mapping')).toBeInTheDocument();
    expect(field('input')).toHaveTextContent('Select a column');
    expect(field('reference')).toHaveTextContent('Select a column');
    expect(mapping()).toEqual({});
    expect(await screen.findByText('2 checks need mapping')).toBeInTheDocument();
    expect(readSampleRows).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');
  });

  it('flags a column that some sampled rows lack and does not let its check pass', async () => {
    const { user } = renderFlow(
      { 'a.csv': [{ prompt: 'a', completion: 'b' }, { prompt: 'c' }] },
      FILE_A
    );
    await screen.findByText('2 checks need mapping');
    expect(screen.queryByText(/every row/i)).not.toBeInTheDocument();

    await mapColumn(user, 'reference', 'completion');

    const note = await screen.findByText(/every row/i);
    const [owner] = screen
      .getAllByTestId('nv-form-field-root')
      .filter((fieldRoot) => fieldRoot.contains(note));
    expect(within(owner).getByRole('combobox')).toBe(field('reference'));
    expect(await screen.findByText('1 check failed')).toBeInTheDocument();
    expect(screen.getByTestId('fileset-check-reference-col')).toHaveTextContent(/Failed:/);
    expect(screen.getByTestId('fileset-check-input-col')).toHaveTextContent(/Needs mapping:/);
    expect(screen.queryByText(/checks? passed/)).not.toBeInTheDocument();
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');

    await mapColumn(user, 'input', 'prompt');

    expect(await screen.findByText('1 check passed')).toBeInTheDocument();
    expect(screen.getByTestId('fileset-check-reference-col')).toHaveTextContent(/Failed:/);
    expect(screen.getByText(/every row/i)).toBeInTheDocument();
    expect(screen.getByTestId('is-valid')).toHaveTextContent('false');
  });
});
