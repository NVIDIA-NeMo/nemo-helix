// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { useReloadOnChunkLoadError } from '@nemo/common/src/hooks/useReloadOnChunkLoadError';
import { useRouteError } from 'react-router';

/**
 * errorElement for the root layout route. Reloads when the error is a page file that no longer
 * exists (Studio was upgraded under this tab); otherwise shows the full-page error.
 */
export const RootErrorElement = () => {
  const error = useRouteError();
  const reloading = useReloadOnChunkLoadError(error);
  if (reloading) {
    return null;
  }
  return <ErrorMessage height="100vh" />;
};
