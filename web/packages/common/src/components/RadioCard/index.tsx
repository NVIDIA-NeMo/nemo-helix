/*
 * SPDX-FileCopyrightText: Copyright (c) 2023 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */
import { isDefined } from '@nemo/common/src/utils/isDefined';
import {
  Card,
  CardControl,
  Flex,
  type RadioGroupInput,
  type RadioGroupItem,
  Text,
  useRadioGroupRootContext,
} from '@nvidia/foundations-react-core';
import cn from 'classnames';
import { type ChangeEvent, type ComponentProps, type FC, type ReactNode, useId } from 'react';

/** @deprecated Use KUI's tile radio group instead; see {@link RadioCard}. */
export interface RadioCardProps extends Omit<ComponentProps<typeof RadioGroupItem>, 'children'> {
  /** The radio value. */
  value: string;
  /** Primary label (e.g. "Radio Label") */
  label: ReactNode;
  /** Optional secondary description text */
  description?: ReactNode;
  /** Single-row tile metrics: 12px padding over a 4px gap, not 24px and 8px. */
  compact?: boolean;
  /** Type scale for the label and description. Defaults suit a full-size card. */
  labelKind?: ComponentProps<typeof Text>['kind'];
  descriptionKind?: ComponentProps<typeof Text>['kind'];
  /** Rendered at the end of the label row, pushed right — a status or metadata Badge. Must not be interactive. */
  slotEnd?: ReactNode;
  /** Optional icon or element shown between the radio indicator and the label */
  icon?: ReactNode;
  /** Id for the label text element. Defaults to a generated id unique on the page. */
  labelId?: string;
  /** Which side of the card the radio indicator renders on. @default "right" */
  labelSide?: 'left' | 'right';
  /** Shows the radio indicator dot; when false the selected border alone conveys state. @default true */
  showIndicator?: boolean;
  /**
   * Overrides the checked state read from the enclosing RadioGroupRoot.
   * @deprecated The group's `value` drives the checked state; this prop is no longer needed.
   */
  checked?: boolean;
  /** Whether the radio is disabled. Defaults to the group's `disabled`. */
  disabled?: boolean;
  /** Additional attributes for the inner components. */
  attributes?: {
    Card?: Partial<ComponentProps<typeof Card>>;
    /** @deprecated Forwarded to the card's `<label>` element. */
    RadioGroupItem?: Partial<ComponentProps<typeof RadioGroupItem>>;
    /** @deprecated Forwarded to the card's native radio input. */
    RadioGroupInput?: Partial<ComponentProps<typeof RadioGroupInput>>;
  };
}

/**
 * A selectable card for one option of a radio group, with an optional icon, label and description.
 * The whole card is a `<label>` around KUI's `CardControl`, so clicking anywhere on it selects the
 * option, and the card takes its selected, focus and disabled styling from the native radio.
 * Use inside RadioGroupRoot; give the group a `name` so arrow keys move between cards.
 *
 * Do not put interactive elements (links, buttons, inputs) inside the card.
 *
 * @deprecated Use KUI's tile radio group instead: `RadioGroupRoot kind="tile"` with a
 * `RadioGroupItem` and `RadioGroupInput` per option. KUI then draws the tile, the radio dot and
 * every state. Put the dot in the title row so it stays centred on the title. This component
 * stays exported only so existing plugins keep working, and will be removed in a later release.
 *
 * @example
 * <RadioGroupRoot kind="tile" name="choice" value={value} onValueChange={setValue}>
 *   <RadioGroupItem>
 *     <Stack gap="density-xs" className="flex-1">
 *       <Flex align="center" justify="between" gap="density-md">
 *         <Text kind="body/bold/md">Option A</Text>
 *         <RadioGroupInput value="a" />
 *       </Flex>
 *       <Text kind="body/regular/sm" color="secondary">First option</Text>
 *     </Stack>
 *   </RadioGroupItem>
 * </RadioGroupRoot>
 */
export const RadioCard: FC<RadioCardProps> = ({
  label,
  description,
  icon,
  slotEnd,
  compact = false,
  labelKind = 'body/bold/lg',
  descriptionKind = 'body/regular/md',
  value,
  labelId,
  labelSide = 'right',
  showIndicator: showIndicatorProp = true,
  checked,
  disabled,
  className,
  attributes = {},
  ...labelProps
}) => {
  const group = useRadioGroupRootContext();
  const generatedId = useId();
  const id = labelId ?? `${generatedId}-label`;
  const hasDescription = isDefined(description);

  // Same precedence as KUI's RadioGroupInput: explicit prop, then the group's value, then its default.
  const checkedProps =
    checked !== undefined
      ? { checked }
      : group.value !== undefined
        ? { checked: group.value === value }
        : group.defaultValue !== undefined
          ? { defaultChecked: group.defaultValue === value }
          : {};

  // Props only KUI's RadioGroupInput understood are handled here, not passed to the native input.
  const {
    onChange: inputOnChange,
    onValueChange: inputOnValueChange,
    showIndicator: inputShowIndicator,
    danger: inputDanger,
    error: inputError,
    ...inputAttributes
  } = attributes.RadioGroupInput ?? {};
  // The old RadioGroupInput let its attributes override the card's own prop.
  const showIndicator = inputShowIndicator ?? showIndicatorProp;
  const handleChange = (event: ChangeEvent<HTMLInputElement>) => {
    inputOnChange?.(event);
    if (event.target.checked) {
      inputOnValueChange?.(value);
      group.onValueChange?.(value);
    }
  };

  /** With no indicator the icon takes its column, so the description clears it too. */
  const iconColumn = !showIndicator && icon != null;

  const textStartClass =
    'text-left ' +
    ((showIndicator && labelSide === 'right') || iconColumn ? 'col-start-2' : 'col-start-1');
  const labelClass = `${textStartClass} row-start-1`;
  const descriptionClass = `${textStartClass} row-start-2`;

  // The native input is absolutely positioned by KUI, so it leaves grid flow entirely.
  const colClass = !showIndicator
    ? iconColumn
      ? '[&_.nv-card-content]:grid-cols-[auto_1fr]'
      : '[&_.nv-card-content]:grid-cols-1'
    : labelSide === 'right'
      ? '[&_.nv-card-content]:grid-cols-[auto_1fr]'
      : '[&_.nv-card-content]:grid-cols-[1fr_auto]';
  // Compact emits its own row gap rather than overriding `gap-2!`, which would race.
  const gapClass = !hasDescription
    ? '[&_.nv-card-content]:gap-0! [&_.nv-card-content]:gap-x-2!'
    : compact
      ? '[&_.nv-card-content]:gap-x-2! [&_.nv-card-content]:gap-y-1!'
      : '[&_.nv-card-content]:gap-2!';
  const rowGapClass = hasDescription && !compact ? '[&_.nv-card-content]:row-gap-2' : '';
  const paddingClass = compact ? '[&_.nv-card-content]:p-3!' : '';
  const cardContentClass = `[&_.nv-card-content]:grid ${colClass} [&_.nv-card-content]:grid-rows-[auto_auto] [&_.nv-card-content]:items-center! [&_.nv-card-content]:w-full ${gapClass} ${rowGapClass} ${paddingClass}`;

  return (
    <Card asChild className={cn('group', cardContentClass, className)} {...attributes.Card}>
      <label {...labelProps} {...attributes.RadioGroupItem}>
        <CardControl
          type="radio"
          name={group.name}
          value={value}
          disabled={disabled ?? group.disabled}
          required={group.required}
          data-danger={inputDanger || undefined}
          aria-invalid={(inputError ?? group.error) || undefined}
          aria-labelledby={id}
          {...checkedProps}
          {...inputAttributes}
          className={cn('peer', inputAttributes.className)}
          onChange={handleChange}
        />
        {showIndicator && (
          // Decorative radio dot drawn from the input's state; KUI's CardControl is visually hidden.
          <span
            aria-hidden
            className={cn(
              'row-start-1 grid size-4 shrink-0 place-items-center rounded-full border',
              'border-interaction-base bg-interaction-base',
              'motion-safe:transition-[border-color,border-width,background-color]',
              'group-hover:border-interaction-hover',
              'peer-checked:border-[5px] peer-checked:border-(color:--background-color-interaction-primary-base) peer-checked:bg-(--text-color-accent-black)',
              'peer-disabled:border-interaction-disabled peer-disabled:bg-interaction-disabled',
              'peer-checked:peer-disabled:border-transparent peer-checked:peer-disabled:bg-(--border-color-interaction-disabled)',
              labelSide === 'right' ? 'col-start-1' : 'col-start-2'
            )}
          />
        )}
        {iconColumn && (
          <Flex
            align="center"
            aria-hidden
            className="col-start-1 row-span-2 row-start-1 shrink-0 self-start pt-0.5 text-base-foreground"
          >
            {icon}
          </Flex>
        )}
        {/* Single column for label + description (separate from the radio indicator column) */}
        <Flex direction="col" gap="density-sm" className={labelClass}>
          <Flex
            gap="density-md"
            align="center"
            className={cn('min-h-0', slotEnd != null && 'w-full')}
          >
            {icon != null && !iconColumn && (
              <Flex align="center" className="shrink-0 text-base-foreground" aria-hidden>
                {icon}
              </Flex>
            )}
            <Text kind={labelKind} id={id}>
              {label}
            </Text>
            {slotEnd != null && <div className="ml-auto shrink-0">{slotEnd}</div>}
          </Flex>
        </Flex>
        {hasDescription && (
          <Text kind={descriptionKind} className={`${descriptionClass} text-secondary`}>
            {description}
          </Text>
        )}
      </label>
    </Card>
  );
};
