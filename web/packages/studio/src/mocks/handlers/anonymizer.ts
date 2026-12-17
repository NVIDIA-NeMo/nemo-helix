// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isPlainObject } from '@nemo/common/src/utils/isPlainObject';
import {
  getAnonymizerGetEvaluateJobLogsQueryKey,
  getAnonymizerGetEvaluateJobQueryKey,
  getAnonymizerListEvaluateJobResultsQueryKey,
  getAnonymizerListEvaluateJobsQueryKey,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import type {
  EvaluateJob,
  EvaluateJobRequest,
  EvaluateJobsPage,
  HelixJobLogPage,
  HelixJobResultResponse,
} from '@nemo/sdk/generated/anonymizer/schema';
import { FileStorageType } from '@nemo/sdk/generated/anonymizer/schema/FileStorageType';
import { HelixJobStatus } from '@nemo/sdk/generated/anonymizer/schema/HelixJobStatus';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { http, HttpResponse } from 'msw';

export const ANONYMIZER_EVALUATE_JOBS_URL = mockApiUrl(
  getAnonymizerListEvaluateJobsQueryKey,
  ':workspace'
);
export const ANONYMIZER_EVALUATE_JOB_URL = mockApiUrl(
  getAnonymizerGetEvaluateJobQueryKey,
  ':workspace',
  ':name'
);
export const ANONYMIZER_EVALUATE_JOB_LOGS_URL = mockApiUrl(
  getAnonymizerGetEvaluateJobLogsQueryKey,
  ':workspace',
  ':name'
);
export const ANONYMIZER_EVALUATE_JOB_RESULTS_URL = mockApiUrl(
  getAnonymizerListEvaluateJobResultsQueryKey,
  ':workspace',
  ':name'
);

export const anonymizerEvaluateJob = (
  name: string,
  runJobName: string,
  status: HelixJobStatus = HelixJobStatus.completed
): EvaluateJob =>
  ({
    name,
    workspace: 'default',
    status,
    created_at: '2026-06-02T10:00:00Z',
    updated_at: '2026-06-02T10:05:00Z',
    spec: { request: { job: runJobName } },
  }) as unknown as EvaluateJob;

export const anonymizerJobResult = (job: string): HelixJobResultResponse => ({
  name: 'artifacts',
  job,
  workspace: 'default',
  artifact_url: `default/${job}-fileset#results/attempt-1/artifacts`,
  artifact_storage_type: FileStorageType.fileset,
});

const emptyLogs: HelixJobLogPage = { data: [], total: 0, next_page: '', prev_page: '' };

const runJobFilter = (request: Request): string | undefined => {
  const raw = new URL(request.url).searchParams.get('filter');
  if (!raw) {
    return undefined;
  }
  const parsed: unknown = JSON.parse(raw);
  const clause = isPlainObject(parsed) ? parsed['spec.request.job'] : undefined;
  return isPlainObject(clause) && typeof clause.$eq === 'string' ? clause.$eq : undefined;
};

export const anonymizerEvaluateJobHandlers = (
  jobs: () => EvaluateJob[],
  results: (job: string) => HelixJobResultResponse[] = () => []
) => {
  const created: EvaluateJob[] = [];
  const allJobs = () => [...created, ...jobs()];

  return [
    http.get(ANONYMIZER_EVALUATE_JOBS_URL, ({ request }) => {
      const runJobName = runJobFilter(request);
      const data = allJobs().filter(
        (job) => runJobName === undefined || job.spec.request.job === runJobName
      );
      return HttpResponse.json({
        data,
        pagination: {
          page: 1,
          page_size: data.length,
          current_page_size: data.length,
          total_pages: data.length > 0 ? 1 : 0,
          total_results: data.length,
        },
      } satisfies EvaluateJobsPage);
    }),
    http.post(ANONYMIZER_EVALUATE_JOBS_URL, async ({ request }) => {
      const body = (await request.json()) as EvaluateJobRequest;
      const job = anonymizerEvaluateJob(
        body.name ?? `evaluate-${body.spec.job}`,
        body.spec.job,
        HelixJobStatus.created
      );
      created.unshift(job);
      return HttpResponse.json(job);
    }),
    http.get(ANONYMIZER_EVALUATE_JOB_URL, ({ params }) => {
      const job = allJobs().find(({ name }) => name === params.name);
      if (!job) {
        return HttpResponse.json({ detail: 'Not found' }, { status: 404 });
      }
      return HttpResponse.json(job);
    }),
    http.get(ANONYMIZER_EVALUATE_JOB_LOGS_URL, () => HttpResponse.json(emptyLogs)),
    http.get(ANONYMIZER_EVALUATE_JOB_RESULTS_URL, ({ params }) =>
      HttpResponse.json({ data: results(String(params.name)) })
    ),
  ];
};
