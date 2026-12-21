// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import { Accordion, Badge, Flex, Grid, Stack, Text } from '@nvidia/foundations-react-core';
import { EntityLabelBadge } from '@studio/components/AnonymizerRecordView/EntityLabelBadge';
import {
  VERDICT_LABELS,
  type AgreementCheck,
  type AttributeCheck,
  type CoverageCheck,
  type DetectionCheck,
  type EntityFinding,
  type JudgeScore,
  type RecordEvaluation,
  type RelationCheck,
  type ReplacementFinding,
  type Verdict,
} from '@studio/components/AnonymizerRecordView/evaluation';
import {
  RecordTable,
  type RecordTableColumns,
} from '@studio/components/AnonymizerRecordView/RecordTable';
import { capitalize } from '@studio/util/strings';
import { memo, useCallback, type ComponentProps, type FC, type ReactNode } from 'react';

type BadgeColor = ComponentProps<typeof Badge>['color'];

const VERDICT_COLORS: Record<Verdict, BadgeColor> = {
  satisfied: 'green',
  partial: 'yellow',
  notSatisfied: 'red',
  unavailable: 'gray',
};

const JUDGE_SCORE_COLORS: Record<string, BadgeColor> = {
  high: 'green',
  medium: 'yellow',
  low: 'red',
};

const VerdictBadge: FC<{ readonly verdict: Verdict }> = ({ verdict }) => (
  <Badge color={VERDICT_COLORS[verdict]} kind={verdict === 'unavailable' ? 'outline' : 'solid'}>
    {VERDICT_LABELS[verdict]}
  </Badge>
);

const PassBadge: FC<{ readonly passes: boolean }> = ({ passes }) => (
  <Badge color={passes ? 'green' : 'red'} kind="solid">
    {passes ? 'Pass' : 'Fail'}
  </Badge>
);

const CellText: FC<{ readonly children: ReactNode }> = ({ children }) => (
  <Text kind="body/regular/sm" className="whitespace-normal break-words">
    {children}
  </Text>
);

const VerdictValue: FC<{ readonly verdict: Verdict; readonly detail?: string }> = ({
  verdict,
  detail,
}) => (
  <Flex align="center" gap="density-sm" wrap="wrap">
    <VerdictBadge verdict={verdict} />
    {detail && verdict !== 'unavailable' ? (
      <Text className="text-secondary" kind="body/regular/sm">
        {detail}
      </Text>
    ) : null}
  </Flex>
);

const ScoreValue: FC<{ readonly score: number; readonly detail?: string }> = ({
  score,
  detail,
}) => (
  <Flex align="center" gap="density-sm" wrap="wrap">
    <Text kind="body/bold/sm">{score.toFixed(2)}</Text>
    {detail ? (
      <Text className="text-secondary" kind="body/regular/sm">
        {detail}
      </Text>
    ) : null}
  </Flex>
);

const agreementDetail = ({ agreed, total }: AgreementCheck<unknown>): string | undefined =>
  total > 0 ? `Judge agreement ${agreed}/${total}` : undefined;

const coverageDetail = ({ score, candidates, missed }: CoverageCheck): string | undefined => {
  if (candidates === 0) {
    return 'No candidates found';
  }
  if (candidates === null || score === null) {
    return undefined;
  }
  const covered = Math.max(candidates - missed.length, 0);
  return `${covered}/${candidates} (${Math.round(score * 100)}%)`;
};

/** Rewrite reports coverage as a score, as the library's own report does; Replace as a verdict. */
const CoverageValue: FC<{ readonly coverage: CoverageCheck; readonly isRewrite: boolean }> = ({
  coverage,
  isRewrite,
}) => {
  const detail = coverageDetail(coverage);
  if (isRewrite && coverage.score !== null && coverage.candidates !== 0) {
    return <ScoreValue score={coverage.score} detail={detail} />;
  }
  return <VerdictValue verdict={coverage.verdict} detail={detail} />;
};

const DetectionValue: FC<{ readonly detection: DetectionCheck; readonly isRewrite: boolean }> = ({
  detection,
  isRewrite,
}) => {
  const detail = agreementDetail(detection);
  if (isRewrite && detection.score !== null) {
    return <ScoreValue score={detection.score} detail={detail} />;
  }
  return <VerdictValue verdict={detection.verdict} detail={detail} />;
};

const EntityFindingsTable: FC<{ readonly rows: readonly EntityFinding[] }> = ({ rows }) => {
  const makeColumns = useCallback<RecordTableColumns<EntityFinding>>(
    (col) => [
      col.accessor('value', {
        header: 'Value',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
      col.accessor('label', {
        header: 'Label',
        cell: ({ getValue }) => <EntityLabelBadge label={getValue()} />,
      }),
      col.accessor('reasoning', {
        header: 'Reason',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
    ],
    []
  );
  return <RecordTable makeColumns={makeColumns} rows={rows} />;
};

const ReplacementFindingsTable: FC<{ readonly rows: readonly ReplacementFinding[] }> = ({
  rows,
}) => {
  const makeColumns = useCallback<RecordTableColumns<ReplacementFinding>>(
    (col) => [
      col.accessor('original', {
        header: 'Original',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
      col.accessor('label', {
        header: 'Label',
        cell: ({ getValue }) => <EntityLabelBadge label={getValue()} />,
      }),
      col.accessor('synthetic', {
        header: 'Replacement',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
      col.accessor('reasoning', {
        header: 'Reason',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
    ],
    []
  );
  return <RecordTable makeColumns={makeColumns} rows={rows} />;
};

const AttributeChecksTable: FC<{ readonly rows: readonly AttributeCheck[] }> = ({ rows }) => {
  const makeColumns = useCallback<RecordTableColumns<AttributeCheck>>(
    (col) => [
      col.accessor('original', {
        header: 'Original',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
      col.accessor('label', {
        header: 'Label',
        cell: ({ getValue }) => <EntityLabelBadge label={getValue()} />,
      }),
      col.accessor('synthetic', {
        header: 'Replacement',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
      col.accessor('attributes', {
        header: 'Attributes',
        cell: ({ getValue }) => <CellText>{getValue().join(', ')}</CellText>,
      }),
      col.accessor('passes', {
        header: 'Status',
        cell: ({ getValue }) => <PassBadge passes={getValue()} />,
      }),
      col.accessor('reasoning', {
        header: 'Reason',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
    ],
    []
  );
  return <RecordTable makeColumns={makeColumns} rows={rows} />;
};

const RelationChecksTable: FC<{ readonly rows: readonly RelationCheck[] }> = ({ rows }) => {
  const makeColumns = useCallback<RecordTableColumns<RelationCheck>>(
    (col) => [
      col.accessor('description', {
        header: 'Relation',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
      col.accessor('entities', {
        header: 'Entities',
        cell: ({ getValue }) => <CellText>{getValue().join(', ')}</CellText>,
      }),
      col.accessor('passes', {
        header: 'Status',
        cell: ({ getValue }) => <PassBadge passes={getValue()} />,
      }),
      col.accessor('reasoning', {
        header: 'Reason',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
    ],
    []
  );
  return <RecordTable makeColumns={makeColumns} rows={rows} />;
};

const JudgeScoresTable: FC<{ readonly rows: readonly JudgeScore[] }> = ({ rows }) => {
  const makeColumns = useCallback<RecordTableColumns<JudgeScore>>(
    (col) => [
      col.accessor('criterion', {
        header: 'Criterion',
        cell: ({ getValue }) => <CellText>{capitalize(getValue())}</CellText>,
      }),
      col.accessor('score', {
        header: 'Score',
        cell: ({ getValue }) => <JudgeScoreBadge score={getValue()} />,
      }),
      col.accessor('reasoning', {
        header: 'Reason',
        cell: ({ getValue }) => <CellText>{getValue()}</CellText>,
      }),
    ],
    []
  );
  return <RecordTable makeColumns={makeColumns} rows={rows} />;
};

const JudgeScoreBadge: FC<{ readonly score: string }> = ({ score }) => (
  <Badge color={JUDGE_SCORE_COLORS[score.toLowerCase()] ?? 'gray'} kind="solid">
    {capitalize(score)}
  </Badge>
);

interface EvaluationSectionProps {
  readonly evaluation: RecordEvaluation;
}

export const EvaluationSection: FC<EvaluationSectionProps> = memo(({ evaluation }) => {
  const {
    isRewrite,
    coverage,
    detection,
    typeFidelity,
    attributeFidelity,
    relationalConsistency,
    judgeScores,
  } = evaluation;

  const drilldowns: ComponentProps<typeof Accordion>['items'] = [];
  if (judgeScores?.length) {
    drilldowns.push({
      value: 'judge',
      slotTrigger: 'Judge reasoning',
      slotContent: <JudgeScoresTable rows={judgeScores} />,
    });
  }
  if (coverage?.missed.length) {
    drilldowns.push({
      value: 'coverage',
      slotTrigger: `Missed entities (${coverage.missed.length})`,
      slotContent: <EntityFindingsTable rows={coverage.missed} />,
    });
  }
  if (detection?.items.length) {
    drilldowns.push({
      value: 'detection',
      slotTrigger: `Rejected detections (${detection.items.length})`,
      slotContent: <EntityFindingsTable rows={detection.items} />,
    });
  }
  if (typeFidelity?.items.length) {
    drilldowns.push({
      value: 'type',
      slotTrigger: `Flagged replacements (${typeFidelity.items.length})`,
      slotContent: <ReplacementFindingsTable rows={typeFidelity.items} />,
    });
  }
  if (attributeFidelity?.items.length) {
    drilldowns.push({
      value: 'attribute',
      slotTrigger: `Attribute checks (${attributeFidelity.items.length})`,
      slotContent: <AttributeChecksTable rows={attributeFidelity.items} />,
    });
  }
  if (relationalConsistency?.items.length) {
    drilldowns.push({
      value: 'relational',
      slotTrigger: `Relation checks (${relationalConsistency.items.length})`,
      slotContent: <RelationChecksTable rows={relationalConsistency.items} />,
    });
  }

  return (
    <Stack gap="density-lg">
      <Grid cols={{ base: 2, md: 3 }} gap="density-lg">
        {judgeScores?.length === 0 ? (
          <KVPair
            orientation="vertical"
            label="Judge"
            value={<VerdictBadge verdict="unavailable" />}
          />
        ) : null}
        {judgeScores?.map(({ criterion, score }) => (
          <KVPair
            key={criterion}
            orientation="vertical"
            label={capitalize(criterion)}
            value={<JudgeScoreBadge score={score} />}
          />
        ))}
        {coverage ? (
          <KVPair
            orientation="vertical"
            label="Entity Coverage"
            value={<CoverageValue coverage={coverage} isRewrite={isRewrite} />}
          />
        ) : null}
        {detection ? (
          <KVPair
            orientation="vertical"
            label="Detection Validity"
            value={<DetectionValue detection={detection} isRewrite={isRewrite} />}
          />
        ) : null}
        {typeFidelity ? (
          <KVPair
            orientation="vertical"
            label="Type Fidelity"
            value={
              <VerdictValue verdict={typeFidelity.verdict} detail={agreementDetail(typeFidelity)} />
            }
          />
        ) : null}
        {attributeFidelity ? (
          <KVPair
            orientation="vertical"
            label="Attribute Fidelity"
            value={
              <VerdictValue
                verdict={attributeFidelity.verdict}
                detail={agreementDetail(attributeFidelity)}
              />
            }
          />
        ) : null}
        {relationalConsistency ? (
          <KVPair
            orientation="vertical"
            label="Relational Consistency"
            value={
              <VerdictValue
                verdict={relationalConsistency.verdict}
                detail={agreementDetail(relationalConsistency)}
              />
            }
          />
        ) : null}
      </Grid>
      {drilldowns.length ? <Accordion background="none" items={drilldowns} /> : null}
    </Stack>
  );
});

EvaluationSection.displayName = 'EvaluationSection';
