// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  Avatar,
  Button,
  Divider,
  DropdownContent,
  DropdownHeading,
  DropdownItem,
  DropdownRoot,
  DropdownTrigger,
  Flex,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import type { FC } from 'react';

export interface UserMenuProfile {
  name: string;
  email: string;
}

export interface UserMenuProps {
  /** Signed-in user. Without one the menu only offers the actions that don't need a session. */
  profile?: UserMenuProfile;
  onSignOut: () => void | Promise<void>;
  /** Adds a "Report a Trace" item when provided. */
  onReportTrace?: () => void;
  defaultOpen?: boolean;
}

/** The account menu in the global nav: who is signed in, plus sign out at the end. */
export const UserMenu: FC<UserMenuProps> = ({
  profile,
  onSignOut,
  onReportTrace,
  defaultOpen = false,
}) => (
  <DropdownRoot defaultOpen={defaultOpen}>
    <DropdownTrigger asChild>
      <Button color="neutral" kind="tertiary" className="p-0">
        <Avatar fallback={profile?.name.charAt(0) || 'N'} interactive />
        {profile && (
          <Stack align="start" className="px-2" gap="density-xs">
            <Text fontSize="14">{profile.name}</Text>
          </Stack>
        )}
      </Button>
    </DropdownTrigger>
    <DropdownContent align="end" className="w-[300px] mt-[8px]" density="spacious">
      {profile && (
        <DropdownHeading>
          <Text fontSize="14" kind="label/bold/sm" className="text-center w-full">
            {profile.email}
          </Text>
        </DropdownHeading>
      )}
      {onReportTrace && <DropdownItem onClick={onReportTrace}>Report a Trace</DropdownItem>}
      {profile && (
        <>
          <Divider />
          <DropdownItem onClick={onSignOut}>
            <Flex gap="density-lg" align="center">
              Sign Out
            </Flex>
          </DropdownItem>
        </>
      )}
    </DropdownContent>
  </DropdownRoot>
);
