// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { browserPage } from '@nemo/common/src/utils/browserPage';
import {
  CHUNK_RELOAD_GUARD_KEY,
  resetChunkLoadRecovery,
} from '@nemo/common/src/utils/chunkLoadRecovery';
import { suppressConsoleError } from '@nemo/testing/utils/suppress-console';
import { RootErrorElement } from '@studio/routes/RootLayout/RootErrorElement';
import { render, screen } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router';

const renderWithError = (error: Error) => {
  const Throwing = () => {
    throw error;
  };
  const router = createMemoryRouter([
    { path: '/', element: <Throwing />, errorElement: <RootErrorElement /> },
  ]);
  return render(<RouterProvider router={router} />);
};

describe('RootErrorElement', () => {
  beforeEach(() => {
    suppressConsoleError('The above error occurred in', 'React Router caught the following error');
    resetChunkLoadRecovery();
    window.sessionStorage.removeItem(CHUNK_RELOAD_GUARD_KEY);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('reloads instead of showing an error when a page file no longer exists', () => {
    const reload = vi.spyOn(browserPage, 'reload').mockImplementation(() => {});
    renderWithError(
      new TypeError('Failed to fetch dynamically imported module: /studio/assets/a.js')
    );

    expect(reload).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('button', { name: 'Refresh Page' })).not.toBeInTheDocument();
  });

  it('shows the full-page error when the reload cannot be recorded', () => {
    const reload = vi.spyOn(browserPage, 'reload').mockImplementation(() => {});
    vi.spyOn(window.sessionStorage, 'setItem').mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });
    renderWithError(
      new TypeError('Failed to fetch dynamically imported module: /studio/assets/a.js')
    );

    expect(reload).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Refresh Page' })).toBeInTheDocument();
  });

  it('shows the full-page error for other errors', () => {
    const reload = vi.spyOn(browserPage, 'reload').mockImplementation(() => {});
    renderWithError(new Error('boom'));

    expect(reload).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Refresh Page' })).toBeInTheDocument();
  });
});
