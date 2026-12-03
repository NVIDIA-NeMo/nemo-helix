// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/// <reference types="vite/client" />
/// <reference types="vitest/globals" />

// Common's components import stylesheets; typed from source, so tsc sees them.
declare module '*.css';

// Common's model icons are svgr imports; Studio types them via vite-plugin-svgr/client.
declare module '*.svg?react' {
  import type { FC, SVGProps } from 'react';

  const ReactComponent: FC<SVGProps<SVGSVGElement>>;
  export default ReactComponent;
}
