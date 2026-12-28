// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { GuardrailCheckEntity } from '@studio/api/guardrail-checks/types';
import {
  getMockGuardrailCheck,
  resetGuardrailMocks,
  seedMockGuardrailCheck,
} from '@studio/mocks/handlers/guardrails';
import { GuardrailTestCard } from '@studio/routes/guardrails/GuardrailChecksTab/GuardrailTestCard';
import { menuFor } from '@studio/tests/util/menuFor';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const CHECK_NAME = 'conversation';

const savedCheck = () => getMockGuardrailCheck(CHECK_NAME)!;
const savedContents = () => savedCheck().data.messages.map(({ content }) => content);
const shownContents = () =>
  screen
    .getAllByTestId('guardrail-check-message-content')
    .map((element) => (element as HTMLTextAreaElement).value);

const renderCard = (contents = ['first', 'second', 'third']) => {
  seedMockGuardrailCheck(CHECK_NAME, {
    data: { messages: contents.map((content) => ({ role: 'user', content })), runs: [] },
  });
  let flush: (() => Promise<GuardrailCheckEntity>) | null = null;
  render(
    <TestProviders>
      <GuardrailTestCard
        check={structuredClone(savedCheck())}
        index={0}
        workspace="default"
        registerFlush={(_, next) => {
          flush = next;
        }}
      />
    </TestProviders>
  );
  return { user: userEvent.setup(), flush: () => flush!() };
};

describe('GuardrailTestCard', () => {
  beforeEach(() => {
    resetGuardrailMocks();
  });

  it('saves one blank message when a message is added', async () => {
    const { user } = renderCard(['first']);

    await user.click(screen.getByRole('button', { name: 'Add Message' }));

    await waitFor(() => expect(savedCheck().db_version).toBe(2));
    expect(savedContents()).toEqual(['first', '']);
    expect(shownContents()).toEqual(['first', '']);
  });

  it('moves a message across several rows from its handle', async () => {
    const { user } = renderCard();

    screen.getByRole('button', { name: 'Move row 1' }).focus();
    await user.keyboard('{End}');

    await waitFor(() => expect(savedContents()).toEqual(['second', 'third', 'first']));
    expect(shownContents()).toEqual(['second', 'third', 'first']);
  });

  it('saves every move when several are made before the first save returns', async () => {
    const { user } = renderCard();

    screen.getByRole('button', { name: 'Move row 1' }).focus();
    await user.keyboard('{ArrowDown}{ArrowDown}{ArrowUp}');

    await waitFor(() => expect(savedCheck().db_version).toBe(4));
    expect(savedContents()).toEqual(['second', 'first', 'third']);
    expect(shownContents()).toEqual(['second', 'first', 'third']);
  });

  it('keeps the same row elements after a save', async () => {
    const { user } = renderCard();
    const handle = screen.getByRole('button', { name: 'Move row 1' });

    handle.focus();
    await user.keyboard('{ArrowDown}');
    await waitFor(() => expect(savedCheck().db_version).toBe(2));

    expect(screen.getByRole('button', { name: 'Move row 2' })).toBe(handle);
  });

  describe('focus', () => {
    beforeAll(() => vi.unstubAllGlobals());

    it('moves to the text of an added message', async () => {
      const { user } = renderCard(['first']);

      await user.click(screen.getByRole('button', { name: 'Add Message' }));
      await waitFor(() => expect(screen.getByRole('textbox', { name: 'Message 2' })).toHaveFocus());
      await user.keyboard('typed');

      expect(shownContents()).toEqual(['first', 'typed']);
    });

    it('moves to the text of a duplicated message', async () => {
      const { user } = renderCard(['first', 'second']);

      const trigger = screen.getByRole('button', { name: 'Actions for row 1' });
      await user.click(trigger);
      await user.click(within(menuFor(trigger)).getByRole('menuitem', { name: 'Duplicate' }));

      await waitFor(() => expect(screen.getByRole('textbox', { name: 'Message 2' })).toHaveFocus());
    });
  });

  it('moves and duplicates a message from its row menu', async () => {
    const { user } = renderCard();

    const getMenuItem = (position: number, name: string) => {
      const trigger = screen.getByRole('button', { name: `Actions for row ${position}` });
      return within(menuFor(trigger)).getByRole('menuitem', { name });
    };

    expect(getMenuItem(1, 'Move up')).toBeDisabled();
    expect(getMenuItem(3, 'Move down')).toBeDisabled();

    await user.click(getMenuItem(3, 'Move up'));
    await waitFor(() => expect(savedContents()).toEqual(['first', 'third', 'second']));

    await user.click(getMenuItem(1, 'Duplicate'));
    await waitFor(() => expect(savedContents()).toEqual(['first', 'first', 'third', 'second']));
    expect(shownContents()).toEqual(['first', 'first', 'third', 'second']);
  });

  it('removes a message but keeps at least one', async () => {
    const { user } = renderCard(['first', 'second']);

    await user.click(screen.getByRole('button', { name: 'Remove row 1' }));

    await waitFor(() => expect(savedContents()).toEqual(['second']));
    expect(screen.getByRole('button', { name: 'Remove row 1' })).toBeDisabled();
  });

  it('does not save text typed after a move as part of that move', async () => {
    const { user, flush } = renderCard(['first', 'second']);

    screen.getByRole('button', { name: 'Move row 1' }).focus();
    await user.keyboard('{ArrowDown}');
    await user.type(screen.getByRole('textbox', { name: 'Message 2' }), ' edited');
    await user.tab();
    await user.click(document.body);

    const flushed = await flush();
    expect(flushed.data.messages.map(({ content }) => content)).toEqual(['second', 'first edited']);
    expect(savedContents()).toEqual(['second', 'first edited']);
  });
});
