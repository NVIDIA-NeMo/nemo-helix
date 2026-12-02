// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  FilesetFieldMapping,
  type FilesetFieldMappingProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFieldMapping';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const renderSection = (overrides: Partial<FilesetFieldMappingProps> = {}) => {
  const onChange = vi.fn<FilesetFieldMappingProps['onChange']>();
  const props: FilesetFieldMappingProps = {
    active: true,
    title: 'Field mapping',
    helpText: 'Choose the file column that feeds each field.',
    requiredColumns: ['input', 'reference'],
    columns: ['prompt', 'completion'],
    rows: [{ prompt: 'What is 2 + 2?', completion: '4' }],
    mapping: {},
    onChange,
    ...overrides,
  };
  const view = render(<FilesetFieldMapping {...props} />);
  return { ...view, onChange, user: userEvent.setup() };
};

const field = (requiredColumn: string) =>
  screen.getByRole('combobox', { name: `Source column for ${requiredColumn}` });

// The menus' options stay in the DOM while closed (jsdom has no popover), so scope to one field's.
const optionsOf = (requiredColumn: string) =>
  within(screen.getByRole('listbox', { name: `Source column for ${requiredColumn}` })).getAllByRole(
    'option'
  );

// An option's accessible name also holds its tooltip's text, so match the start of the name.
const optionFor = (requiredColumn: string, column: string) =>
  within(screen.getByRole('listbox', { name: `Source column for ${requiredColumn}` })).getByRole(
    'option',
    { name: new RegExp(`^dataset\\.${column}(?!\\w)`) }
  );

const openField = async (user: ReturnType<typeof userEvent.setup>, requiredColumn: string) => {
  await user.click(field(requiredColumn));
  expect(field(requiredColumn)).toHaveAttribute('aria-expanded', 'true');
};

// A tooltip's content is in the DOM while it is closed, so only open ones count as shown.
const openTooltips = () =>
  screen.queryAllByRole('tooltip').filter((tooltip) => tooltip.dataset.state === 'open');

const expectOpenPreview = async (heading: string, text: string) => {
  await waitFor(() => expect(openTooltips()).toHaveLength(1));
  const [tooltip] = openTooltips();
  expect(tooltip).toHaveTextContent(heading);
  expect(tooltip).toHaveTextContent(text);
};

describe('FilesetFieldMapping', () => {
  it('renders nothing while inactive', () => {
    const { container } = renderSection({ active: false });

    expect(container).toBeEmptyDOMElement();
  });

  it('shows the title, the help text and one labelled select per required column', () => {
    renderSection();

    expect(screen.getByText('Field mapping')).toBeInTheDocument();
    expect(screen.getByText('Choose the file column that feeds each field.')).toBeInTheDocument();
    expect(screen.getAllByRole('combobox')).toHaveLength(2);
    expect(screen.getByText('input')).toBeInTheDocument();
    expect(screen.getByText('reference')).toBeInTheDocument();
    expect(field('input')).toBeInTheDocument();
    expect(field('reference')).toBeInTheDocument();
  });

  it('offers every detected column as dataset.<column>, valued by the bare column', async () => {
    const { user } = renderSection();

    await openField(user, 'input');

    const options = optionsOf('input');
    expect(options).toHaveLength(2);
    expect(options[0]).toHaveTextContent(/^dataset\.prompt/);
    expect(options[1]).toHaveTextContent(/^dataset\.completion/);
    expect(options.map((option) => option.getAttribute('value'))).toEqual(['prompt', 'completion']);
  });

  it('asks for a column where none resolves and shows the resolved source where one does', () => {
    renderSection({ mapping: { reference: 'completion' } });

    expect(field('input')).toHaveTextContent('Select a column');
    expect(field('reference')).toHaveTextContent('dataset.completion');
    expect(field('reference')).not.toHaveTextContent('Select a column');
  });

  it('reports the chosen column once, with the field it was chosen for', async () => {
    const { user, onChange } = renderSection();

    await openField(user, 'reference');
    await user.click(optionFor('reference', 'completion'));

    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange).toHaveBeenCalledWith('reference', 'completion');
  });

  it('keeps showing the mapping it is given until the parent changes it', async () => {
    const { user, onChange } = renderSection({ mapping: { input: 'prompt' } });

    await openField(user, 'input');
    await user.click(optionFor('input', 'completion'));

    expect(onChange).toHaveBeenCalledWith('input', 'completion');
    expect(field('input')).toHaveTextContent('dataset.prompt');
    expect(field('input')).not.toHaveTextContent('dataset.completion');
  });

  describe('without columns', () => {
    it('keeps the select enabled and lists a single disabled "No columns detected" option', async () => {
      const { user, onChange } = renderSection({ columns: [], rows: [] });

      expect(field('input')).toBeEnabled();
      await openField(user, 'input');

      const options = optionsOf('input');
      expect(options).toHaveLength(1);
      expect(options[0]).toHaveTextContent('No columns detected');
      expect(options[0]).toBeDisabled();
      await user.click(options[0]);
      expect(onChange).not.toHaveBeenCalled();
    });

    it('says the columns are loading, never that none were detected, while the rows load', async () => {
      const { user } = renderSection({ columns: [], rows: undefined, isLoadingRows: true });

      expect(field('input')).toBeEnabled();
      await openField(user, 'input');

      const options = optionsOf('input');
      expect(options).toHaveLength(1);
      expect(options[0]).toHaveTextContent('Loading columns…');
      expect(options[0]).toBeDisabled();
      expect(screen.queryByText('No columns detected')).not.toBeInTheDocument();
    });
  });

  describe('partial columns', () => {
    const rows = [{ prompt: 'a', completion: 'b' }, { prompt: 'c' }];

    it('asks for a column present in every row only under the field whose column is missing from some rows', () => {
      renderSection({ rows, mapping: { input: 'prompt', reference: 'completion' } });

      const note = screen.getByText(/every row/i);
      const [owner] = screen
        .getAllByTestId('nv-form-field-root')
        .filter((fieldRoot) => fieldRoot.contains(note));
      expect(within(owner).getByRole('combobox')).toBe(field('reference'));
      expect(within(owner).queryByRole('combobox', { name: /input/ })).not.toBeInTheDocument();
    });

    it('says nothing when the chosen columns are in every row', () => {
      renderSection({ rows, mapping: { input: 'prompt' } });

      expect(field('input')).toHaveTextContent('dataset.prompt');
      expect(screen.queryByText(/every row/i)).not.toBeInTheDocument();
    });

    it('says nothing for a field with no source column', () => {
      renderSection({ rows, mapping: {} });

      expect(field('input')).toHaveTextContent('Select a column');
      expect(screen.queryByText(/every row/i)).not.toBeInTheDocument();
    });
  });

  describe('value preview', () => {
    it('shows the first row value of an option on hover', async () => {
      const { user } = renderSection();
      await openField(user, 'input');
      expect(openTooltips()).toHaveLength(0);

      await user.hover(within(optionFor('input', 'prompt')).getByText('dataset.prompt'));

      await expectOpenPreview('Row 1 · prompt', 'What is 2 + 2?');
    });

    it('shows the first row value of an option that gets keyboard focus', async () => {
      const { user } = renderSection();
      await openField(user, 'input');
      expect(openTooltips()).toHaveLength(0);

      await user.keyboard('{ArrowDown}');

      expect(optionFor('input', 'prompt')).toHaveFocus();
      await expectOpenPreview('Row 1 · prompt', 'What is 2 + 2?');

      await user.keyboard('{ArrowDown}');

      expect(optionFor('input', 'completion')).toHaveFocus();
      await expectOpenPreview('Row 1 · completion', '4');
    });

    it('shows the selected column value on hover while the menu is closed', async () => {
      const { user } = renderSection({ mapping: { input: 'prompt' } });
      expect(field('input')).toHaveAttribute('aria-expanded', 'false');

      await user.hover(within(field('input')).getByText('dataset.prompt'));

      await expectOpenPreview('Row 1 · prompt', 'What is 2 + 2?');
    });

    it('shows the selected column value when the closed select gets keyboard focus', async () => {
      const { user } = renderSection({ mapping: { input: 'prompt' } });

      await user.tab();

      expect(field('input')).toHaveFocus();
      await expectOpenPreview('Row 1 · prompt', 'What is 2 + 2?');
    });

    it('has no value to preview for a field without a source column', async () => {
      const { user } = renderSection();

      await user.hover(field('input'));
      await user.tab();

      expect(openTooltips()).toHaveLength(0);
    });
  });
});
