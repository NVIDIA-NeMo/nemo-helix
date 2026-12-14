// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Moon, SunHigh } from '@nemo/icons/icons';
import { Button, type Theme, Tooltip, useTheme } from '@nvidia/foundations-react-core';
import { useRegisterCommands } from '@studio/components/CommandPalette/hooks';
import type { StudioCommand } from '@studio/components/CommandPalette/types';
import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { UI_THEME } from '@studio/util/localStorage';
import { useMemo } from 'react';

/**
 * @remarks
 * A component that will render a CTA to toggle between light and dark themes.
 */
export function ThemeSwitch() {
  const { theme, setTheme } = useTheme();
  const [, setSavedTheme] = useLocalStorage<Theme>(UI_THEME, 'system');

  const nextTheme = theme === 'light' ? 'dark' : 'light';

  const commands = useMemo<StudioCommand[]>(
    () => [
      {
        id: 'view.toggle-theme',
        title: `Switch to ${nextTheme} theme`,
        section: 'Actions',
        keywords: ['theme', 'appearance', 'dark mode', 'light mode'],
        perform: () => {
          setTheme(nextTheme);
          setSavedTheme(nextTheme);
        },
      },
    ],
    [nextTheme, setTheme, setSavedTheme]
  );
  useRegisterCommands(commands);

  const changeTheme = (newTheme: Theme) => {
    setTheme(newTheme);
    setSavedTheme(newTheme);
  };

  return (
    <Tooltip slotContent={`Switch to ${theme === 'light' ? 'dark' : 'light'} theme`} side="bottom">
      <Button
        aria-label={`Switch to ${theme === 'light' ? 'dark' : 'light'} theme`}
        color="neutral"
        onClick={() => changeTheme(theme === 'light' ? 'dark' : 'light')}
        kind="tertiary"
        size="medium"
      >
        {theme === 'light' ? <Moon /> : <SunHigh />}
      </Button>
    </Tooltip>
  );
}
