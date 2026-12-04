// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MagnifyingGlass } from '@nemo/icons/icons';
import { Kbd, Modal, Stack, Text, TextInput } from '@nvidia/foundations-react-core';
import type { CommandGroup, CommandItem } from '@studio/components/CommandPalette/types';
import { getShortcutKeyLabels } from '@studio/util/keyboard';
import { type FC, type KeyboardEvent, useEffect, useId, useMemo, useState } from 'react';

/** The dialog's accessible name. */
export const COMMAND_PALETTE_LABEL = 'Command palette';
/** The search field's accessible name. */
export const COMMAND_PALETTE_SEARCH_LABEL = 'Search pages, actions, and entities';

export interface CommandPaletteProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  query: string;
  onQueryChange: (query: string) => void;
  /** Results for `query`, already filtered, in display order. */
  groups: readonly CommandGroup[];
  /** True while results for `query` are still arriving. */
  isSearching?: boolean;
  /** Runs the picked row. The palette has already asked to close. */
  onActivate: (item: CommandItem) => void;
}

const SearchIcon = <MagnifyingGlass variant="line" />;

/**
 * The command palette dialog.
 *
 * KUI has no command menu, and its Combobox and Autocomplete fill a field from a popover, so this
 * follows the WAI-ARIA combobox pattern inside a KUI Modal: focus stays in the search field, the
 * arrow keys move `aria-activedescendant` through a grouped listbox, Enter runs the active row,
 * and Escape (the dialog's own cancel) closes it. A polite status region announces the result
 * count.
 */
export const CommandPalette: FC<CommandPaletteProps> = ({
  open,
  onOpenChange,
  query,
  onQueryChange,
  groups,
  isSearching = false,
  onActivate,
}) => {
  const baseId = useId();
  const inputId = `${baseId}-input`;
  const listboxId = `${baseId}-listbox`;
  const optionId = (item: CommandItem) => `${baseId}-option-${item.id}`;

  const items = useMemo(() => groups.flatMap((group) => group.items), [groups]);
  // Tracks the row, not its position, so results arriving later don't move the highlight.
  const [activeId, setActiveId] = useState<string | null>(null);
  const activeIndex = Math.max(
    0,
    items.findIndex((item) => item.id === activeId)
  );
  const activeItem: CommandItem | undefined = items[activeIndex];

  useEffect(() => {
    // The Modal opens its <dialog> in an effect of its own, which runs before this one.
    if (open) document.getElementById(inputId)?.focus();
  }, [open, inputId]);

  const activate = (item: CommandItem) => {
    onOpenChange(false);
    onActivate(item);
  };

  const move = (step: 1 | -1) => {
    if (items.length === 0) return;
    const next = items[(activeIndex + step + items.length) % items.length];
    setActiveId(next.id);
    document.getElementById(optionId(next))?.scrollIntoView({ block: 'nearest' });
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      move(event.key === 'ArrowDown' ? 1 : -1);
    } else if (event.key === 'Enter' && activeItem) {
      event.preventDefault();
      activate(activeItem);
    }
  };

  const handleQueryChange = (next: string) => {
    setActiveId(null);
    onQueryChange(next);
  };

  const trimmedQuery = query.trim();
  let status = '';
  if (isSearching) {
    status = 'Searching...';
  } else if (trimmedQuery) {
    status = items.length === 1 ? '1 result' : `${items.length} results`;
  }
  const keys = getShortcutKeyLabels();

  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      portal
      hideCloseButton
      closeOnClickOutside
      className="w-[min(40rem,calc(100vw-2rem))]"
      // Without a heading, KUI labels the dialog by a hidden "Modal Content" heading; name it here.
      attributes={{
        ModalDialog: { 'aria-label': COMMAND_PALETTE_LABEL, 'aria-labelledby': undefined },
      }}
      slotFooter={
        <div aria-hidden="true" className="flex w-full items-center gap-density-lg text-secondary">
          <span className="flex items-center gap-density-sm">
            <Kbd items={[keys.arrowUp, keys.arrowDown]} size="small" />
            <Text kind="body/regular/xs">Move</Text>
          </span>
          <span className="flex items-center gap-density-sm">
            <Kbd size="small">{keys.enter}</Kbd>
            <Text kind="body/regular/xs">Open</Text>
          </span>
          <span className="flex items-center gap-density-sm">
            <Kbd size="small">{keys.escape}</Kbd>
            <Text kind="body/regular/xs">Close</Text>
          </span>
        </div>
      }
    >
      <Stack gap="density-md">
        <TextInput
          value={query}
          onValueChange={handleQueryChange}
          placeholder="Search pages, actions, and entities..."
          slotStart={SearchIcon}
          attributes={{
            Input: {
              id: inputId,
              role: 'combobox',
              'aria-label': COMMAND_PALETTE_SEARCH_LABEL,
              'aria-expanded': true,
              'aria-controls': listboxId,
              'aria-autocomplete': 'list',
              'aria-activedescendant': activeItem ? optionId(activeItem) : undefined,
              autoComplete: 'off',
              spellCheck: false,
              onKeyDown: handleKeyDown,
            },
          }}
        />
        <div role="status" className="sr-only">
          {status}
        </div>
        {items.length === 0 && trimmedQuery ? (
          <Text kind="body/regular/sm" className="px-density-md py-density-lg text-secondary">
            {isSearching ? 'Searching...' : `No results for "${trimmedQuery}"`}
          </Text>
        ) : null}
        <div
          id={listboxId}
          role="listbox"
          aria-label="Results"
          className="max-h-[min(24rem,60vh)] overflow-y-auto"
        >
          {groups.map((group, groupIndex) => {
            const headingId = `${baseId}-group-${groupIndex}`;
            return (
              <div key={group.heading} role="group" aria-labelledby={headingId}>
                <div id={headingId} role="presentation" className="px-density-md py-density-sm">
                  <Text kind="label/bold/sm" className="text-secondary">
                    {group.heading}
                  </Text>
                </div>
                {group.items.map((item) => {
                  const isActive = item.id === activeItem?.id;
                  return (
                    <div
                      key={item.id}
                      id={optionId(item)}
                      role="option"
                      aria-selected={isActive}
                      tabIndex={-1}
                      className={`flex cursor-pointer items-center gap-density-md rounded-md px-density-md py-density-sm ${isActive ? 'bg-surface-hover' : ''}`}
                      onMouseMove={() => {
                        if (!isActive) setActiveId(item.id);
                      }}
                      // Keep focus (and the screen reader's place) in the search field.
                      onMouseDown={(event) => event.preventDefault()}
                      onClick={() => activate(item)}
                    >
                      <span aria-hidden="true" className="flex size-4 shrink-0 items-center">
                        {item.icon}
                      </span>
                      <Text kind="body/regular/sm" className="min-w-0 truncate">
                        {item.label}
                      </Text>
                      {item.description ? (
                        <Text kind="body/regular/xs" className="ml-auto shrink-0 text-secondary">
                          {item.description}
                        </Text>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            );
          })}
        </div>
        {isSearching && items.length > 0 ? (
          <Text kind="body/regular/xs" className="px-density-md text-secondary">
            Searching...
          </Text>
        ) : null}
      </Stack>
    </Modal>
  );
};
