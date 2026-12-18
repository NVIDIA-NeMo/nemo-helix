// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { configureLogger } from '@nemo/common/src/utils/logger';
import { registerPrefetchRoutes } from '@nemo/common/src/utils/prefetchRoute';
import {
  ThemeProvider as KaizenThemeProvider,
  type Theme,
  TooltipProvider,
} from '@nvidia/foundations-react-core';
import { queryClient } from '@studio/api/queryClient';
import { BASE_URL, OTEL_SERVICE_NAME } from '@studio/constants/environment';
import { StudioAuthProvider } from '@studio/providers/auth/StudioAuthProvider';
import { routes } from '@studio/routes';
import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { UI_THEME } from '@studio/util/localStorage';
import { logVersion } from '@studio/util/logVersion';
import { QueryClientProvider } from '@tanstack/react-query';
import { StrictMode } from 'react';
import { createBrowserRouter } from 'react-router';
import { RouterProvider } from 'react-router/dom';

// Note: there is a bug in react-router that does not clean up blockers correctly,
// so that if a new router is created while a blocker is active, you will see a
// warning about 'A router only supports one blocker at a time'. https://github.com/remix-run/react-router/issues/11430
// This will only affect local development for us because we only create the router
// once and do not dynamically set it up / tear it down like some other people
// who are experiencing the problem, and react-router's own blocking example
// manually disposes of the router upon hot reload, so we are folowing their lead.
// https://github.com/remix-run/react-router/blob/main/examples/navigation-blocking/src/app.tsx#L42C1-L44C2
if (import.meta.hot) {
  import.meta.hot.dispose(() => router.dispose());
}

// Before the router exists, so the first hover on a link can already prefetch its page's code.
registerPrefetchRoutes(routes);
const router = createBrowserRouter(routes, { basename: BASE_URL ?? '/' });
configureLogger(OTEL_SERVICE_NAME);
logVersion();

export const App = () => {
  const [savedTheme] = useLocalStorage<Theme>(UI_THEME, 'dark');

  return (
    <StrictMode>
      <KaizenThemeProvider
        global
        density="standard"
        theme={savedTheme}
        // eslint-disable-next-line no-restricted-syntax
        style={{ height: '100%' }}
      >
        <QueryClientProvider client={queryClient}>
          <StudioAuthProvider>
            <TooltipProvider>
              <RouterProvider router={router} />
            </TooltipProvider>
          </StudioAuthProvider>
        </QueryClientProvider>
      </KaizenThemeProvider>
    </StrictMode>
  );
};
