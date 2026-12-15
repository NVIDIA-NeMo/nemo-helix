// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export type ConnectionStatus = 'online' | 'offline' | 'unreachable';

export const useConnectionStatus = (): ConnectionStatus => 'online';
