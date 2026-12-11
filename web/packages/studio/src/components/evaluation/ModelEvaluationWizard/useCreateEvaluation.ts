// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getErrorMessage,
  isConflictError,
  isNotFoundError,
} from '@nemo/common/src/api/common/utils';
import { useModelEntity } from '@nemo/common/src/api/models/useModelEntity';
import { parseFilesetLocation } from '@nemo/common/src/components/DatasetFileSelect/parseFilesetLocation';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { logger } from '@nemo/common/src/utils/logger';
import { toInferenceModelName } from '@nemo/common/src/utils/models';
import { useEvalsCreateEvaluateJob } from '@nemo/sdk/generated/evals/evals-plugin-jobs-routes';
import type { EvaluateJobRequest, MetricInline } from '@nemo/sdk/generated/evals/schema';
import { deleteEvaluation } from '@nemo/sdk/generated/platform/evaluations';
import { getExperiment } from '@nemo/sdk/generated/platform/experiments';
import { getGatewayProxyGetQueryKey } from '@nemo/sdk/generated/platform/inference-gateway';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { createEvalConfigFileset } from '@studio/api/evaluation/eval-config-fileset';
import { buildEvaluationSpec } from '@studio/components/evaluation/EvalWizard/buildEvaluationSpec';
import {
  type DatasetBindings,
  type EvaluationFormValues,
  NEW_CONFIG,
} from '@studio/components/evaluation/EvalWizard/types';
import {
  createRunEvaluation,
  evalConfigFilename,
} from '@studio/components/evaluation/experimentEvalConfig';
import {
  buildEvalJobName,
  MODEL_EVAL_CONFIG_DESCRIPTION,
  serializeEvalConfig,
} from '@studio/components/evaluation/submitEvaluationJob';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getEvaluationResultDetailsRoute } from '@studio/routes/utils';
import { parseEvaluationModelValue } from '@studio/util/evaluations';
import { toWorkspaceModelRef } from '@studio/util/models';
import { useRef, useState } from 'react';
import { useNavigate } from 'react-router';

/** The dataset's name for the Intake Evaluation: its fileset, qualified by workspace only when that
 *  is not the current one, the same label the agent evaluation form records. A dataset that is not
 *  a fileset reference falls back to the configuration's own name, which is stable per config. */
export const evaluationDatasetName = (
  dataset: string | null,
  workspace: string,
  fallback: string
): string => {
  const location = dataset ? parseFilesetLocation(dataset, workspace) : null;
  if (!location) {
    return fallback;
  }
  return location.workspace === workspace
    ? location.name
    : `${location.workspace}/${location.name}`;
};

/** Whether the server answered the request with a client error (4xx), which means it refused it and
 *  created nothing. A transport failure has no response and a 5xx may follow a partial success, so
 *  neither proves that. A 409 does not either: the job's name is unique to this submit, so a conflict
 *  on it means the job already exists (for example a retry after a lost response, further along). */
const wasRejectedByServer = (error: unknown): boolean => {
  const status = (error as { response?: { status?: number } } | null)?.response?.status ?? 0;
  return status >= 400 && status < 500 && status !== 409;
};

/**
 * @param selectedModel The current `model` form value, watched by the caller. An
 *   adapter's parent entity has to be fetched before submit, for the workspace
 *   its composite name carries -- and a hook cannot run inside the submit
 *   handler.
 */
export function useCreateEvaluation(selectedModel: string = '') {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const toast = useToast();
  const { mutateAsync: createEvaluateJob, isPending } = useEvalsCreateEvaluateJob();
  const [submitting, setSubmitting] = useState(false);
  const inFlight = useRef(false);

  const { modelUrn, adapterName } = parseEvaluationModelValue(selectedModel);
  const parentModel = useModelEntity(modelUrn, { enabled: Boolean(adapterName) });

  /** The base model's Inference Gateway route, for the one target a ref cannot
   *  name. Built the same way `useChatCompletion` builds it for an adapter chat:
   *  route on the base model, and let the gateway read the adapter from the
   *  model field. Model targets no longer go near this -- the server resolves
   *  their ref to a URL the job can reach, which a browser origin is not.
   *
   *  Taken off the entity, not the page: the gateway finds the base VirtualModel
   *  by the URL's workspace, and this is the same entity the composite name was
   *  built from, so the two cannot disagree about which model it is. */
  const baseModelGatewayUrl = (model: ModelEntity): string => {
    const [path] = getGatewayProxyGetQueryKey(model.workspace, model.name, 'v1/');
    return `${PLATFORM_BASE_URL}${path}`;
  };

  /** The run's `spec.target`, or undefined once the failure has been reported.
   *
   *  A model is sent as a `workspace/name` ref and resolved server-side, which
   *  is what keeps the browser's origin out of the job's URL.
   *
   *  An adapter cannot be: a ref resolves by looking up a VirtualModel or model
   *  entity of that name, and a LoRA adapter has neither. It stays an inline
   *  model, addressed exactly as chat addresses one -- routed on the BASE
   *  model's gateway URL, with the composite `base&adapters/{workspace}/{adapter}`
   *  in the model field, which the gateway splits to resolve the adapter through
   *  the base model's VirtualModel. So the adapter inherits that VM's middleware,
   *  and no provider has to be resolved -- it rides whatever serves its base.
   *  The job proxies inline key-less gateway models by path, so this URL's origin
   *  is replaced just as a resolved ref's would be.
   */
  const buildTarget = (modelValue: string): string | { url: string; name: string } | undefined => {
    const { modelUrn, adapterName: adapter } = parseEvaluationModelValue(modelValue);
    if (!adapter) {
      return toWorkspaceModelRef(workspace, modelUrn);
    }

    // The composite carries the adapter's OWN workspace, which may differ from
    // its base model's, so it has to come off the entity rather than be assumed.
    const adapterEntity = parentModel?.adapters?.find((entry) => entry.name === adapter);
    if (!parentModel || !adapterEntity) {
      toast.error(
        parentModel
          ? `"${modelUrn}" has no adapter named "${adapter}".`
          : 'Still loading the selected adapter. Try again in a moment.'
      );
      return undefined;
    }
    return {
      url: baseModelGatewayUrl(parentModel),
      name: toInferenceModelName(parentModel, adapterEntity),
    };
  };

  /** Creates the Intake Evaluation this run publishes under, in the experiment the user chose, and
   *  returns its name. Failures are re-raised as plain errors naming the experiment: this runs
   *  inside the submit's `try`, where any 409 is read as "that configuration name is taken", and an
   *  Evaluation conflict is not that. */
  const createRunEvaluationIn = async (
    experimentName: string,
    fileset: string,
    dataset: string | null,
    claim: (name: string | undefined) => void
  ): Promise<string> => {
    try {
      const experiment = await getExperiment(workspace, experimentName);
      // Chosen here rather than inside `createRunEvaluation`, and handed to `claim` before the
      // request goes out: Intake can store the Evaluation and still fail the response, and the
      // caller can only remove an Evaluation whose name it already knows.
      const name = buildEvalJobName(experiment.name);
      claim(name);
      try {
        return await createRunEvaluation(workspace, {
          experimentIds: [experiment.id],
          name,
          nameStem: experiment.name,
          filesetName: fileset,
          datasetName: evaluationDatasetName(dataset, workspace, fileset),
        });
      } catch (createError) {
        // A conflict means an Evaluation of that name already existed, so it is not ours to remove.
        if (isConflictError(createError)) {
          claim(undefined);
        }
        throw createError;
      }
    } catch (error) {
      throw new Error(
        `Could not add the run to experiment "${experimentName}": ${getErrorMessage(error as Error, 'request failed')}`,
        { cause: error }
      );
    }
  };

  const createEvaluation = async (
    values: EvaluationFormValues,
    bindings: DatasetBindings,
    onNameConflict?: (name: string) => void
  ) => {
    const spec = buildEvaluationSpec(values, bindings, workspace);

    // Reusing a saved config: `configSource` IS the fileset it lives in, so the
    // run takes its name from there and writes nothing. Authoring: the fileset
    // takes the name the user typed, verbatim.
    const reusing = Boolean(values.configSource) && values.configSource !== NEW_CONFIG;
    const fileset = reusing ? values.configSource : values.name;

    // A model goes as a ref for the server to resolve; an adapter, which a ref
    // cannot name, goes inline. See `buildTarget`.
    const target = buildTarget(values.model);
    if (!target) {
      return;
    }

    // One submit at a time. The job mutation's own pending flag only starts once the job request
    // goes out, after the Evaluation and configuration have been written, so a second click before
    // that would create a second Evaluation (or run).
    if (inFlight.current) {
      return;
    }
    inFlight.current = true;
    setSubmitting(true);

    // Set once the run's Evaluation exists, so a failure after that point can remove it.
    let evaluationName: string | undefined;
    // Set just before the job request goes out: from then on the server may have created the job
    // even though this call fails, and that job publishes into the Evaluation.
    let jobRequested = false;
    try {
      // First, before anything is persisted: an experiment that has gone missing then fails here,
      // and the user can clear it and retry without the configuration already being saved (a retry
      // would otherwise hit a 409 on the fileset). Any later failure removes the Evaluation again.
      // The experiment is optional: with none chosen the run publishes nowhere, as it always has.
      if (values.experiment) {
        await createRunEvaluationIn(values.experiment, fileset, values.dataset, (name) => {
          evaluationName = name;
        });
      }

      if (!reusing) {
        // Persist first: a config that cannot be stored is not worth running, and
        // this way a failed upload leaves no orphan job behind.
        await createEvalConfigFileset(
          workspace,
          fileset,
          new AbortController().signal,
          [
            {
              path: evalConfigFilename('json'),
              content: serializeEvalConfig(spec, 'json'),
              type: 'application/json',
            },
          ],
          MODEL_EVAL_CONFIG_DESCRIPTION
        );
      }

      const request: EvaluateJobRequest = {
        name: buildEvalJobName(fileset),
        spec: {
          dataset: spec.dataset,
          metrics: spec.metrics as unknown as MetricInline[],
          // A Model target REQUIRES params that resolve to RunConfigOnlineModel.
          // `params` is an untagged union whose base RunConfig sets
          // extra="forbid", so an online-only key is what selects the online
          // member -- omitting params, or sending {}, lands on the base class and
          // `resolve_params` raises TypeError. Pydantic only converts ValueError
          // and AssertionError into a 422, so that escapes as an opaque 500.
          // ignore_request_failure stays false so a model 502 fails the job
          // rather than silently scoring the row NaN.
          //
          // parallelism is lowered from the SDK default of 8 because
          // integrate.api.nvidia.com caps CONCURRENT requests per worker at 16,
          // and every row costs two calls -- one generation, one judge -- so the
          // default fans out to roughly that ceiling on its own and the upstream
          // starts returning 503 "ResourceExhausted: Worker local total request
          // limit reached".
          params: { ignore_request_failure: false, parallelism: 4 },
          target,
          prompt_template: spec.prompt_template,
          ...(spec.field_mapping ? { field_mapping: spec.field_mapping } : {}),
          // A model target needs no agent name: it publishes under its model name alone.
          ...(evaluationName
            ? { publication: { intake: { evaluation_name: evaluationName } } }
            : {}),
        },
      };

      jobRequested = true;
      const job = await createEvaluateJob({ workspace, data: request });
      toast.success('Evaluation job created');
      navigate(getEvaluationResultDetailsRoute(workspace, job.name), {
        flushSync: true,
        replace: true,
      });
    } catch (error) {
      // The run never started, so an Evaluation made for it would sit in the experiment forever.
      // But once the job was requested, only a clean HTTP rejection proves there is no job: after a
      // lost response or a 5xx the job may exist, and deleting its Evaluation would fail it at
      // publication. Then the Evaluation stays; an empty one is the lesser harm.
      const jobMayExist = jobRequested && !wasRejectedByServer(error);
      if (evaluationName && !jobMayExist) {
        await deleteEvaluation(workspace, evaluationName).catch((cleanupError: unknown) => {
          // Not found: the create request failed before Intake stored anything, so there is nothing to remove.
          if (!isNotFoundError(cleanupError)) {
            logger.warn(
              `ModelEvaluationWizard: could not remove evaluation "${evaluationName}"`,
              cleanupError
            );
          }
        });
      }
      if (!reusing && isConflictError(error)) {
        onNameConflict?.(fileset);
        return;
      }
      const message = getErrorMessage(error as Error, 'Failed to create evaluation');
      logger.error(`ModelEvaluationWizard: ${message}`);
      toast.error(message);
    } finally {
      inFlight.current = false;
      setSubmitting(false);
    }
  };

  return { createEvaluation, isPending: isPending || submitting };
}
