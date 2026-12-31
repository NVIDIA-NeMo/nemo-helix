// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { zodResolver } from '@hookform/resolvers/zod';
import { ControlledTextArea } from '@nemo/common/src/components/form/ControlledTextArea';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { Add } from '@nemo/icons/icons';
import {
  Button,
  Flex,
  KeyValueEditor,
  KeyValueEditorAddButton,
  KeyValueEditorRemoveButton,
  KeyValueEditorRow,
  ModalContent,
  ModalDialog,
  ModalFooter,
  ModalHeading,
  ModalMain,
  ModalRoot,
  SegmentedControl,
  Stack,
} from '@nvidia/foundations-react-core';
import { type FC, useEffect, useRef } from 'react';
import { useFieldArray, useForm } from 'react-hook-form';
import { z } from 'zod';

/** Coerces to number but treats empty strings as undefined so required checks work. */
const requiredNumber = (message: string) =>
  z.preprocess(
    (val) => (val === '' || val === undefined ? undefined : Number(val)),
    z.number({ required_error: message })
  );

const scoreNameSchema = z
  .string()
  .min(1, 'Score name is required')
  .regex(/^[a-z0-9_]+$/, 'Only lowercase letters, numbers, and underscores allowed');

const scoringCriteriaSchema = z.string().min(1, 'Scoring criteria is required');

const localRangeSchema = z
  .object({
    scoreType: z.literal('range'),
    name: scoreNameSchema,
    description: scoringCriteriaSchema,
    minimum: requiredNumber('Minimum value is required'),
    maximum: requiredNumber('Maximum value is required'),
  })
  .refine((data) => data.minimum < data.maximum, {
    message: 'Minimum must be less than maximum',
    path: ['minimum'],
  });

const localRubricSchema = z.object({
  scoreType: z.literal('rubric'),
  name: scoreNameSchema,
  description: scoringCriteriaSchema,
  rubric: z
    .array(
      z.object({
        label: z.string().min(1, 'Label is required'),
        description: z.string().optional(),
        value: requiredNumber('Required'),
      })
    )
    .min(2, 'At least two rubric items are required'),
});

const localScoreSchema = z.union([localRangeSchema, localRubricSchema]);

type LocalPanelScoreFormData = z.infer<typeof localScoreSchema>;
/** Public alias used by ScoreDefinitions and other consumers. */
export type PanelScoreFormData = LocalPanelScoreFormData;
/** Minimal form shape for components that host a score list. */
export interface MetricPanelFormData {
  body: {
    scores: PanelScoreFormData[];
    [key: string]: unknown;
  };
  [key: string]: unknown;
}
type LocalRangeScoreFormData = z.infer<typeof localRangeSchema>;
type LocalRubricScoreFormData = z.infer<typeof localRubricSchema>;
type ScoreType = LocalPanelScoreFormData['scoreType'];
type ScoreCommonFields = Pick<LocalPanelScoreFormData, 'name' | 'description'>;

interface CachedScoreValues {
  range: LocalRangeScoreFormData;
  rubric: LocalRubricScoreFormData;
}

const DEFAULT_RANGE: LocalRangeScoreFormData = {
  scoreType: 'range',
  name: '',
  description: '',
  minimum: 1,
  maximum: 5,
};

const DEFAULT_RUBRIC: LocalRubricScoreFormData = {
  scoreType: 'rubric',
  name: '',
  description: '',
  rubric: [
    { label: '', description: '', value: '' as unknown as number },
    { label: '', description: '', value: '' as unknown as number },
  ],
};

const isScoreType = (value: string): value is ScoreType => value === 'range' || value === 'rubric';

const withCommonFields = <T extends LocalPanelScoreFormData>(
  score: T,
  commonFields: ScoreCommonFields
): T => ({ ...score, ...commonFields });

const getCommonFields = (score: LocalPanelScoreFormData): ScoreCommonFields => ({
  name: score.name,
  description: score.description,
});

const getCachedScoreValues = (score?: PanelScoreFormData): CachedScoreValues => {
  const range = structuredClone(DEFAULT_RANGE);
  const rubric = structuredClone(DEFAULT_RUBRIC);

  if (!score) {
    return { range, rubric };
  }

  const commonFields = getCommonFields(score);

  if (score.scoreType === 'range') {
    return {
      range: structuredClone(score),
      rubric: withCommonFields(rubric, commonFields),
    };
  }

  return {
    range: withCommonFields(range, commonFields),
    rubric: structuredClone(score),
  };
};

interface ScoreModalProps {
  open: boolean;
  onClose: () => void;
  onSave: (score: PanelScoreFormData) => void;
  initialValues?: PanelScoreFormData;
}

export const ScoreModal: FC<ScoreModalProps> = ({ open, onClose, onSave, initialValues }) => {
  const cachedScoreValues = useRef<CachedScoreValues>(getCachedScoreValues(initialValues));
  const form = useForm<LocalPanelScoreFormData>({
    resolver: zodResolver(localScoreSchema),
    defaultValues: initialValues ?? cachedScoreValues.current.rubric,
  });

  const scoreType = form.watch('scoreType');

  const rubricFields = useFieldArray({
    control: form.control,
    name: 'rubric',
  });

  useEffect(() => {
    if (open) {
      cachedScoreValues.current = getCachedScoreValues(initialValues);
      form.reset(initialValues ?? cachedScoreValues.current.rubric);
    }
  }, [open, initialValues, form]);

  const handleTypeChange = (newType: string) => {
    if (!isScoreType(newType) || newType === scoreType) {
      return;
    }

    const currentScore = form.getValues();
    const commonFields = getCommonFields(currentScore);

    if (currentScore.scoreType === 'range') {
      cachedScoreValues.current.range = currentScore;
    } else {
      cachedScoreValues.current.rubric = currentScore;
    }

    if (newType === 'range') {
      const nextScore = withCommonFields(cachedScoreValues.current.range, commonFields);
      cachedScoreValues.current.range = nextScore;
      form.reset(nextScore);
    } else {
      const nextScore = withCommonFields(cachedScoreValues.current.rubric, commonFields);
      cachedScoreValues.current.rubric = nextScore;
      form.reset(nextScore);
    }
  };

  const handleSubmit = (data: LocalPanelScoreFormData) => {
    onSave(data as PanelScoreFormData);
    onClose();
  };

  const label = initialValues ? 'Edit Score' : 'Add Score';

  return (
    <ModalRoot open={open} onOpenChange={(next) => (next ? undefined : onClose())}>
      <ModalDialog>
        <ModalContent className="w-[560px] max-h-[90vh]">
          <ModalHeading>{label}</ModalHeading>
          <ModalMain className="flex-1 min-h-0 overflow-y-auto">
            <Stack gap="density-lg" className="pt-4">
              <SegmentedControl
                className="w-full"
                value={scoreType}
                onValueChange={handleTypeChange}
                items={[
                  { value: 'rubric', children: 'Rubric' },
                  { value: 'range', children: 'Range' },
                ]}
              />

              <ControlledTextInput
                useControllerProps={{ control: form.control, name: 'name' }}
                label="Name"
                placeholder="e.g., quality"
              />

              <ControlledTextArea
                useControllerProps={{ control: form.control, name: 'description' }}
                label="Scoring Criteria"
                rows={2}
                formFieldProps={{
                  slotHelp: "Tells the judge how to apply this score. Sent in the judge's prompt.",
                }}
              />

              {scoreType === 'range' && (
                <Flex gap="density-lg">
                  <ControlledTextInput
                    useControllerProps={{ control: form.control, name: 'minimum' }}
                    label="Minimum"
                    type="number"
                  />
                  <ControlledTextInput
                    useControllerProps={{ control: form.control, name: 'maximum' }}
                    label="Maximum"
                    type="number"
                  />
                </Flex>
              )}

              {scoreType === 'rubric' && (
                <KeyValueEditor
                  aria-label="Rubric items"
                  columns={[
                    { children: 'Label' },
                    { children: 'Description' },
                    { children: 'Value', size: '80px' },
                  ]}
                  slotFooter={
                    <KeyValueEditorAddButton
                      type="button"
                      onClick={() =>
                        rubricFields.append(
                          {
                            label: '',
                            description: '',
                            value: '' as unknown as number,
                          },
                          { shouldFocus: false }
                        )
                      }
                    >
                      <Add aria-hidden />
                      Add Item
                    </KeyValueEditorAddButton>
                  }
                >
                  {rubricFields.fields.map((field, index) => (
                    <KeyValueEditorRow key={field.id} className="items-start">
                      <ControlledTextInput
                        useControllerProps={{
                          control: form.control,
                          name: `rubric.${index}.label`,
                        }}
                        placeholder="Label"
                        attributes={{ Input: { 'aria-label': `Label ${index + 1}` } }}
                      />
                      <ControlledTextInput
                        useControllerProps={{
                          control: form.control,
                          name: `rubric.${index}.description`,
                        }}
                        placeholder="Description"
                        attributes={{ Input: { 'aria-label': `Description ${index + 1}` } }}
                      />
                      <ControlledTextInput
                        useControllerProps={{
                          control: form.control,
                          name: `rubric.${index}.value`,
                        }}
                        type="number"
                        attributes={{ Input: { 'aria-label': `Value ${index + 1}` } }}
                      />
                      <KeyValueEditorRemoveButton
                        type="button"
                        className="mt-1.5"
                        aria-label={`Remove row ${index + 1}`}
                        disabled={rubricFields.fields.length <= 2}
                        onClick={() => rubricFields.remove(index)}
                      />
                    </KeyValueEditorRow>
                  ))}
                </KeyValueEditor>
              )}
            </Stack>
          </ModalMain>
          <ModalFooter className="flex w-full flex-shrink-0 justify-end gap-2">
            <Button kind="tertiary" type="button" onClick={onClose}>
              Cancel
            </Button>
            <Button type="button" onClick={() => void form.handleSubmit(handleSubmit)()}>
              {label}
            </Button>
          </ModalFooter>
        </ModalContent>
      </ModalDialog>
    </ModalRoot>
  );
};
