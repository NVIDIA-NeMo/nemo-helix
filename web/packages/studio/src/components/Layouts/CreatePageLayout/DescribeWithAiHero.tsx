// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { GradientGlow } from '@nemo/common/src/components/GradientBackground';
import {
  Button,
  Flex,
  Panel,
  Stack,
  Tag,
  TagGroup,
  Text,
  TextArea,
} from '@nvidia/foundations-react-core';
import { LevelHeading } from '@studio/components/Layouts/CreatePageLayout/LevelHeading';
import type { DescribeWithAiHeroProps } from '@studio/components/Layouts/CreatePageLayout/types';
import { BEGINNER } from '@studio/components/StartOptions/levels';
import { type FC, type KeyboardEvent, useState } from 'react';

/** The primary way in: a prompt box, with example prompts that fill it. Presentational only. */
export const DescribeWithAiHero: FC<DescribeWithAiHeroProps> = ({
  disabled = false,
  description,
  placeholder,
  examples = [],
  onSubmit,
}) => {
  const [prompt, setPrompt] = useState('');
  const trimmed = prompt.trim();

  const submit = () => {
    if (trimmed && !disabled) onSubmit(trimmed);
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      submit();
    }
  };

  return (
    <Panel
      elevation="low"
      density="standard"
      className="relative isolate overflow-hidden"
      slotHeading={<LevelHeading title="Describe with AI" level={BEGINNER} />}
    >
      <GradientGlow className="-z-10" />
      <Stack gap="density-lg" onKeyDown={handleKeyDown}>
        {description ? (
          <Text kind="body/regular/md" className="text-secondary">
            {description}
          </Text>
        ) : null}

        <TextArea
          aria-label="Describe what you want to create"
          value={prompt}
          onValueChange={setPrompt}
          placeholder={placeholder}
          rows={5}
        />

        <Flex align="center" justify="between" gap="4" wrap="wrap">
          <TagGroup aria-label="Example prompts" role="group" color="gray" kind="outline">
            {examples.map((example) => {
              const { label, prompt: text } =
                typeof example === 'string' ? { label: example, prompt: example } : example;
              return (
                <Tag key={label} onClick={() => setPrompt(text)}>
                  {label}
                </Tag>
              );
            })}
          </TagGroup>
          <Button color="brand" disabled={disabled || !trimmed} onClick={submit}>
            Continue
          </Button>
        </Flex>
      </Stack>
    </Panel>
  );
};
