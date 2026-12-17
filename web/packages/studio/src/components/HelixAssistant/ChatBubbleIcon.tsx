// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FC, SVGProps } from 'react';

/** A speech bubble with three typing dots. Decorative: the launcher button carries the label. */
export const ChatBubbleIcon: FC<SVGProps<SVGSVGElement>> = (props) => (
  <svg
    viewBox="0 0 48 48"
    fill="none"
    aria-hidden="true"
    focusable="false"
    xmlns="http://www.w3.org/2000/svg"
    {...props}
  >
    <path
      d="M10 6h28a6 6 0 0 1 6 6v18a6 6 0 0 1-6 6H22.5L12.6 43.4A1 1 0 0 1 11 42.6V36h-1a6 6 0 0 1-6-6V12a6 6 0 0 1 6-6Z"
      fill="currentColor"
    />
    <circle cx="16" cy="21" r="2.5" fill="white" />
    <circle cx="24" cy="21" r="2.5" fill="white" />
    <circle cx="32" cy="21" r="2.5" fill="white" />
  </svg>
);
