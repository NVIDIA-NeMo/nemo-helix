// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage, isBadRequestError } from '@nemo/common/src/api/common/utils';
import { Refresh } from '@nemo/icons/icons';
import type { SshHostKey } from '@nemo/sdk/generated/platform/schema';
import { Banner, Button, Checkbox, FormField, Stack, Text } from '@nvidia/foundations-react-core';
import { sshKeyTypeLabel } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/git';
import { retryCannotHelp } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import type { UseQueryResult } from '@tanstack/react-query';
import type { FC } from 'react';

interface HostKeyConfirmationProps {
  hostKeys: UseQueryResult<SshHostKey[], Error>;
  settled: boolean;
  trusted: boolean;
  onTrustedChange: (trusted: boolean) => void;
  host: string | undefined;
  disabled: boolean;
}

/** ssh's first-connection prompt: show the fingerprint, and trust the host only once confirmed. */
export const HostKeyConfirmation: FC<HostKeyConfirmationProps> = ({
  hostKeys,
  settled,
  trusted,
  onTrustedChange,
  host,
  disabled,
}) => {
  if (!settled) {
    return (
      <Text kind="body/regular/sm" color="subtle">
        Fetching host key…
      </Text>
    );
  }

  if (hostKeys.isError) {
    const message = getErrorMessage(hostKeys.error);
    const notAllowed =
      host !== undefined && isBadRequestError(hostKeys.error) && message.includes('allowed list');
    return (
      <Banner
        kind="inline"
        status="error"
        slotActions={
          retryCannotHelp(hostKeys.error) ? undefined : (
            <Button
              kind="secondary"
              size="small"
              type="button"
              disabled={disabled}
              onClick={() => void hostKeys.refetch()}
            >
              <Refresh size="14" aria-hidden />
              Retry
            </Button>
          )
        }
      >
        {notAllowed ? (
          <>
            {host} is not an allowed host. Ask an administrator to add{' '}
            <span className="font-mono">ssh://{host}</span> to the files service&apos;s allowed
            external hosts (<span className="font-mono">files.allowed_external_hosts</span>).
          </>
        ) : (
          `Could not look up the host key: ${message}`
        )}
      </Banner>
    );
  }

  const primary = hostKeys.data?.[0];
  if (!primary) {
    return null;
  }

  return (
    <Stack
      gap="density-md"
      className="rounded-lg bg-surface-sunken p-density-lg"
      data-testid="host-key-confirmation"
    >
      <Banner kind="inline" status="warning">
        Studio has not connected to {host} before. Compare this fingerprint with the one your Git
        host publishes, and trust the host only if they match.
      </Banner>
      <FormField
        labelable={false}
        slotLabel={`${sshKeyTypeLabel(primary.key_type)} key fingerprint`}
      >
        <Text kind="mono/md" className="break-all">
          {primary.fingerprint}
        </Text>
      </FormField>
      <Checkbox
        checked={trusted}
        disabled={disabled}
        onCheckedChange={(checked) => onTrustedChange(checked === true)}
        slotLabel={`The fingerprint matches. Trust ${host}.`}
      />
    </Stack>
  );
};
