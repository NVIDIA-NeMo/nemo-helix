// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  Command,
  type CommandEntry,
  type CommandItemEntry,
  type CommandSectionEntry,
} from '@nvidia/foundations-react-core';
import {
  useCommandRegistryActions,
  useCommandRegistryState,
} from '@studio/components/CommandPalette/hooks';
import { useRecents, type RecentEntry } from '@studio/components/CommandPalette/recents';
import { ResourceTimestamp } from '@studio/components/CommandPalette/ResourceTimestamp';
import { ShortcutKeys } from '@studio/components/CommandPalette/ShortcutKeys';
import { ariaKeyShortcut, isShortcutActive } from '@studio/components/CommandPalette/shortcuts';
import {
  COMMAND_SECTIONS,
  PAGE_COMMAND_PREFIX,
  RECENT_COMMAND_PREFIX,
  WORKSPACE_COMMAND_PREFIX,
  type ResolvedCommand,
} from '@studio/components/CommandPalette/types';
import { usePrefetchOnHighlight } from '@studio/components/CommandPalette/usePrefetchOnHighlight';
import {
  findResourceType,
  matchResourceTypes,
  RESOURCE_TYPES,
  useResourceSearch,
  type ResourceType,
} from '@studio/components/CommandPalette/useResourceSearch';
import { useWorkspaceFromPathIfExists } from '@studio/hooks/useWorkspaceFromPath';
import { iconColorClass } from '@studio/routes/constants';
import { useCallback, useMemo, useState, type FC, type KeyboardEvent, type ReactNode } from 'react';
import { useNavigate } from 'react-router';

/** Typing this first switches the palette from commands to choosing a resource type. */
const RESOURCE_PREFIX = '/';
/** `/agents sup` (type word, space, term) jumps straight into a scoped search for "sup". */
const TYPED_SCOPE = /^\/(\S+)\s+(.*)$/s;

/** A palette row before it becomes a KUI entry: the command plus what Recent and prefetch need. */
interface Row {
  id: string;
  title: string;
  path?: string;
  keywords?: readonly string[];
  icon?: ReactNode;
  description?: ReactNode;
  /** Shown at the end of the row when it has no shortcut to show there. */
  end?: ReactNode;
  command?: ResolvedCommand;
  /** Picking the row changes the palette's mode instead of closing it. */
  keepOpen?: boolean;
  perform: () => void;
}

interface Section {
  heading: string;
  rows: Row[];
}

const fromCommand = (command: ResolvedCommand): Row => ({
  id: command.id,
  title: command.title,
  path: command.path,
  keywords: command.keywords,
  icon: command.icon,
  command,
  perform: command.perform,
});

const typeIcon = (type: ResourceType) => <type.icon className={iconColorClass} />;

/** A page action means nothing on another page, which may reuse its id for its own action. */
const isRecordable = (id: string) => !id.startsWith(PAGE_COMMAND_PREFIX);

interface Props {
  /** False while access to the workspace is unconfirmed or denied; Recent is hidden then. */
  showRecent?: boolean;
}

/**
 * The palette has three modes, all driven by the input:
 * - commands (default): pages and actions, filtered client-side, no network;
 * - picking a type: the input starts with `/`, and the list shows resource types to scope to;
 * - scoped: one resource type is searched by name on the server as the user types.
 */
export const CommandPalette: FC<Props> = ({ showRecent = true }) => {
  const { commands, paletteOpen, isMac, singleKeyShortcutsEnabled } = useCommandRegistryState();
  const actions = useCommandRegistryActions();
  const navigate = useNavigate();
  const workspace = useWorkspaceFromPathIfExists();
  const { recents, addRecent } = useRecents(workspace);
  const [query, setQuery] = useState('');
  const [scope, setScope] = useState<ResourceType | null>(null);
  const picking = scope === null && !!workspace && query.startsWith(RESOURCE_PREFIX);
  const search = useResourceSearch(workspace, scope, query);

  const enterScope = useCallback((type: ResourceType, term = '') => {
    setScope(type);
    setQuery(term);
  }, []);

  // Both are controlled here, so KUI does not clear them on close. Clear them on any close,
  // including the Ctrl+K toggle, which skips onOpenChange.
  const [wasOpen, setWasOpen] = useState(paletteOpen);
  if (wasOpen !== paletteOpen) {
    setWasOpen(paletteOpen);
    if (!paletteOpen) {
      setQuery('');
      setScope(null);
    }
  }

  const onOpenChange = (open: boolean) => actions?.setPaletteOpen(open);

  const onFilterChange = (value: string) => {
    const typed = scope === null && workspace ? TYPED_SCOPE.exec(value) : null;
    const typedType = typed ? findResourceType(typed[1]) : undefined;
    if (typed && typedType) {
      enterScope(typedType, typed[2]);
      return;
    }
    setQuery(value);
  };

  const onInputKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (scope && event.key === 'Backspace' && query === '') {
      // Step back to the type picker, the reverse of autocompleting into the scope.
      event.preventDefault();
      setScope(null);
      setQuery(`${RESOURCE_PREFIX}${scope.key}`);
      return;
    }
    if (picking && event.key === 'Tab' && !event.shiftKey) {
      const [first] = matchResourceTypes(query.slice(RESOURCE_PREFIX.length));
      if (first) {
        event.preventDefault();
        enterScope(first);
      }
    }
  };

  const visible = useMemo(() => commands.filter((command) => !command.hidden), [commands]);

  const typeRows = useCallback(
    (types: readonly ResourceType[], titleFor: (type: ResourceType) => string): Row[] =>
      types.map((type) => ({
        id: `scope.${type.key}`,
        title: titleFor(type),
        keywords: ['search', 'find', type.noun],
        icon: typeIcon(type),
        description: `${RESOURCE_PREFIX}${type.key}`,
        keepOpen: true,
        perform: () => enterScope(type),
      })),
    [enterScope]
  );

  const recentRows = useMemo<Row[]>(() => {
    if (query !== '' || scope || !showRecent) {
      return [];
    }
    const byId = new Map(visible.map((command) => [command.id, command]));
    return recents.flatMap((entry: RecentEntry): Row[] => {
      if (!isRecordable(entry.id)) {
        return [];
      }
      const live = byId.get(entry.id);
      // Recent never shows icons: its rows mix kinds, and a section is all-icons or none.
      if (live) {
        return [
          { ...fromCommand(live), id: `${RECENT_COMMAND_PREFIX}${live.id}`, icon: undefined },
        ];
      }
      // A switch only exists while the workspace does, and must go through switching, not a link.
      if (!entry.path || entry.id.startsWith(WORKSPACE_COMMAND_PREFIX)) {
        return [];
      }
      const { path } = entry;
      return [
        {
          id: `${RECENT_COMMAND_PREFIX}${entry.id}`,
          title: entry.title,
          path,
          perform: () => navigate(path),
        },
      ];
    });
  }, [query, scope, showRecent, visible, recents, navigate]);

  const modeSections = useMemo<Section[]>(() => {
    if (scope) {
      return [
        {
          heading: scope.label,
          rows: search.resources.map((resource) => ({
            id: resource.id,
            title: resource.name,
            path: resource.path,
            icon: typeIcon(scope),
            end: resource.updatedAt ? (
              <ResourceTimestamp datetime={resource.updatedAt} />
            ) : undefined,
            perform: () => navigate(resource.path),
          })),
        },
      ];
    }
    if (picking) {
      const matches = matchResourceTypes(query.slice(RESOURCE_PREFIX.length));
      return [{ heading: 'Search resources', rows: typeRows(matches, (type) => type.label) }];
    }
    const [currentPage, ...rest] = COMMAND_SECTIONS.map((section) => ({
      heading: section as string,
      rows: visible.filter((command) => command.section === section).map(fromCommand),
    }));
    return [
      { heading: 'Recent', rows: recentRows },
      currentPage,
      ...rest,
      // Last, so they never crowd out commands; "search agents" still finds them.
      {
        heading: 'Search resources',
        rows: workspace ? typeRows(RESOURCE_TYPES, (type) => `Search ${type.noun}s…`) : [],
      },
    ];
  }, [scope, picking, query, search.resources, visible, recentRows, typeRows, workspace, navigate]);

  // An empty section would leave its heading behind and hide KUI's empty-state message.
  const sections = useMemo(
    () => modeSections.filter((section) => section.rows.length > 0),
    [modeSections]
  );

  const select = useCallback(
    (row: Row) => {
      // Recent rows keep the underlying id, so picking one moves it back to the top.
      const id = row.id.startsWith(RECENT_COMMAND_PREFIX)
        ? row.id.slice(RECENT_COMMAND_PREFIX.length)
        : row.id;
      if (!row.keepOpen && showRecent && isRecordable(id)) {
        addRecent({ id, title: row.title, path: row.path });
      }
      row.perform();
    },
    [addRecent, showRecent]
  );

  const pathsById = useMemo(
    () =>
      new Map(
        sections.flatMap((section) =>
          section.rows.flatMap((row) => (row.path ? [[row.id, row.path] as const] : []))
        )
      ),
    [sections]
  );
  usePrefetchOnHighlight(paletteOpen, pathsById);

  const items = useMemo<CommandEntry[]>(
    () =>
      sections.map(
        (section): CommandSectionEntry => ({
          kind: 'section',
          slotHeading: section.heading,
          items: section.rows.map((row): CommandItemEntry => {
            // Don't advertise a shortcut the user turned off.
            const shortcut =
              row.command?.shortcut &&
              isShortcutActive(row.command.shortcut, singleKeyShortcutsEnabled)
                ? row.command.shortcut
                : undefined;
            return {
              children: row.title,
              filterValue: [row.title, ...(row.keywords ?? [])].join(' '),
              slotStart: row.icon,
              slotDescription: row.description,
              slotEnd: shortcut ? <ShortcutKeys shortcut={shortcut} isMac={isMac} /> : row.end,
              onSelect: (event) => {
                // KUI closes the menu on select unless the event is cancelled.
                if (row.keepOpen) {
                  event.preventDefault();
                }
                select(row);
              },
              attributes: {
                CommandItem: {
                  'aria-keyshortcuts': shortcut ? ariaKeyShortcut(shortcut, isMac) : undefined,
                  // Read by usePrefetchOnHighlight to find the highlighted row's path.
                  ...({ 'data-command-id': row.id } as object),
                },
              },
            };
          }),
        })
      ),
    [sections, isMac, singleKeyShortcutsEnabled, select]
  );

  const emptyStateMessage = (() => {
    if (!scope) {
      return picking ? 'No resource type by that name' : 'No matching commands';
    }
    if (search.isError) {
      return `Couldn't load ${scope.label.toLowerCase()}`;
    }
    if (search.loading) {
      return 'Searching…';
    }
    return query.trim()
      ? `No ${scope.noun}s match "${query.trim()}"`
      : `No ${scope.noun}s in this workspace`;
  })();

  return (
    <Command
      aria-label="Search"
      placeholder={
        scope
          ? `Search ${scope.noun}s by name… (Backspace to go back)`
          : workspace
            ? 'Search or jump to anything, or type / to search resources'
            : 'Search or jump to anything…'
      }
      emptyStateMessage={emptyStateMessage}
      open={paletteOpen}
      onOpenChange={onOpenChange}
      filterValue={query}
      onFilterChange={onFilterChange}
      // The server matches scoped searches, and the type picker is filtered above.
      filterMatchFn={scope || picking ? 'disable' : undefined}
      items={items}
      attributes={{ CommandInput: { onKeyDown: onInputKeyDown } }}
    />
  );
};
