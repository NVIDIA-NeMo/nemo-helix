// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Close } from '@nemo/icons/icons';
import { useModelsListModels as useListModels } from '@nemo/sdk/generated/platform/models';
import {
  Button,
  ComboboxRoot,
  ComboboxTrigger,
  ComboboxContent,
  ComboboxListbox,
  ComboboxItem,
} from '@nvidia/foundations-react-core';
import { keepPreviousData } from '@tanstack/react-query';
import { useState, type Dispatch, type SetStateAction } from 'react';
import { useDebounce } from 'use-debounce';

type Props = {
  workspace: string;
  selectedModels: string[];
  setSelectedModels: Dispatch<SetStateAction<string[]>>;
};

export const SearchBaseModels = ({ workspace, selectedModels, setSelectedModels }: Props) => {
  const [filter, setFilter] = useState<string>('');

  const [debouncedBaseModelSearch] = useDebounce(filter, 400);

  // The query lags the input by the debounce, so count that gap as loading too.
  const isSearchPending = !!filter && filter !== debouncedBaseModelSearch;

  const handleChange = (value: string) => setSelectedModels([...selectedModels, value]);

  const { data: models, isFetching } = useListModels(
    workspace,
    {
      page: 1,
      page_size: 20,
      filter: {
        workspace,
      },
    },
    {
      query: {
        enabled: !!debouncedBaseModelSearch,
        placeholderData: keepPreviousData,
      },
    }
  );

  const foundModels =
    models?.data
      ?.filter(
        (model) =>
          model?.base_model &&
          typeof model.base_model === 'string' &&
          !selectedModels.includes(model.base_model)
      )
      .reduce((unique: typeof models.data, model) => {
        if (!unique.some((item) => item?.base_model === model.base_model)) {
          unique.push(model);
        }
        return unique;
      }, []) || [];

  return (
    <>
      <ComboboxRoot
        inputValue={filter}
        onInputValueChange={setFilter}
        onValueChange={(value) => {
          setFilter('');
          if (typeof value === 'string') {
            handleChange(value);
          }
        }}
      >
        <ComboboxTrigger placeholder="Search base models..." />
        <ComboboxContent>
          <ComboboxListbox
            loading={isFetching || isSearchPending}
            slotLoading="Searching base models…"
            emptyStateMessage={
              !filter
                ? 'Start typing to search...'
                : selectedModels.length > 0 && foundModels.length === 0
                  ? 'All available models are already selected'
                  : 'No models found matching your search'
            }
          >
            {foundModels.map((model) => (
              <ComboboxItem
                value={model.base_model as string}
                key={`${model.base_model as string}_option`}
              >
                {model.base_model as string}
              </ComboboxItem>
            ))}
          </ComboboxListbox>
        </ComboboxContent>
      </ComboboxRoot>

      <ul className="w-full mt-2 px-1">
        {selectedModels.map((model) => (
          <li key={`${model}_selected`} className="w-full mt-2 inline-flex justify-between">
            {model}{' '}
            <Button
              aria-label="Remove base model from filter"
              size="tiny"
              kind="tertiary"
              onClick={() =>
                setSelectedModels(selectedModels.filter((selectedModel) => selectedModel !== model))
              }
            >
              <Close />
            </Button>
          </li>
        ))}
      </ul>
    </>
  );
};
