// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Button } from '@nvidia/foundations-react-core';
import type { ComponentProps, FC } from 'react';

/**
 * Button for displaying a spinner to convey an in-progress button state
 *
 * @deprecated Use KUI `Button` directly with the `loading` prop instead. `LoadingButton` only forwards to `Button` with `color="brand"`.
 */
export const LoadingButton: FC<ComponentProps<typeof Button>> = (props) => (
  <Button color="brand" {...props} />
);
