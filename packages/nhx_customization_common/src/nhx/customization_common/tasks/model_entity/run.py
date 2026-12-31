# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model entity task entry point.

Usage:
    export NEMO_JOB_STEP_CONFIG_FILE_PATH=<path to job_step_config.json>
    python -m nhx.customization_common.tasks.model_entity --service-name customizer
"""

import hashlib
import json
import logging
import re
import time
from pathlib import Path

from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import (
    ConflictError,
    InternalServerError,
    NemoTransportError,
    NotFoundError,
)
from nemo_helix_plugin.deployment import DeploymentParams, is_unbound_deployment_config
from nemo_helix_plugin.entity_naming import NAME_MAX_LENGTH
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.storage_config import HuggingfaceStorageConfig, NGCStorageConfig
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.models.client import ModelsClient
from nemo_helix_plugin.models.types import (
    ContainerExecutorConfig,
    CreateAdapterRequest,
    CreateModelDeploymentConfigRequest,
    CreateModelDeploymentRequest,
    CreateModelEntityRequest,
    Engine,
    ListDeploymentConfigsQueryParams,
    ListDeploymentsQueryParams,
    Lora,
    ModelDeployment,
    ModelDeploymentConfig,
    ModelDeploymentConfigModelSpec,
    ModelDeploymentStatus,
    ModelEntity,
    ToolCallConfig,
    UpdateAdapterRequest,
    UpdateModelDeploymentConfigRequest,
    UpdateModelDeploymentRequest,
    UpdateModelEntityRequest,
)
from nemo_helix_plugin.models.types import (
    FinetuningType as ModelsFinetuningType,
)
from nemo_helix_plugin.refs import parse_entity_ref
from nemo_helix_plugin.telemetry.events import PUBLIC_MODEL_PUBLISHERS
from nhx.common.client_factory import get_task_nemo_client
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.customization_common.schemas.model_entity import (
    ModelEntityCreationError,
    ModelEntityPhase,
    ModelEntityTaskConfig,
)
from nhx.customization_common.schemas.values import FinetuningType
from nhx.customization_common.service.context import NHXJobContext
from nhx.customization_common.tasks.file_io_progress_reporter import JobsServiceProgressReporter
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

_HF_HUB = "https://huggingface.co"
MAX_RETRIES = 3
INITIAL_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0

ACTIVE_DEPLOYMENT_STATUSES = frozenset(
    {ModelDeploymentStatus.CREATED, ModelDeploymentStatus.PENDING, ModelDeploymentStatus.READY}
)

SPEC_POLL_INTERVAL_SECONDS = 10
SPEC_POLL_TIMEOUT_SECONDS = 600

TRANSIENT_RETRYABLE_EXCEPTIONS = (InternalServerError, NemoTransportError)


def get_config(config_path: Path) -> ModelEntityTaskConfig:
    """Load and validate the model_entity step config from disk."""
    with open(config_path) as f:
        return ModelEntityTaskConfig.model_validate(json.load(f))


# Entity names are at most NAME_MAX_LENGTH (63). A generated deployment name is
# stored as ``{name}-v{version}`` and the deployments plugin derives
# ``{name}-weights``, ``{name}-scratch``, ``{name}-puller``, and ``{name}-server``
# from the same logical name. ``-weights`` is the longest of those suffixes, so
# the generated name itself stops short of 63. Reserving only for ``-v1`` (the
# old 59-character cap) lets ``{name}-weights`` reach 67 and the volume create
# fails with string_pattern_mismatch after the deployment record exists.
_LONGEST_DERIVED_NAME_SUFFIX = "-weights"
MAX_RESOURCE_NAME_LEN = NAME_MAX_LENGTH - len(_LONGEST_DERIVED_NAME_SUFFIX)
MAX_DISCRIMINATOR_LEN = 24
TEMPLATE_DIGEST_LEN = 8


def _sanitize_segment(value: str) -> str:
    """Reduce one free-form segment to the deployment-safe character set."""
    segment = re.sub(r"[^a-z0-9@.+_-]", "-", value.lower())
    return re.sub(r"-+", "-", segment).strip("-")


def template_discriminator(workspace: str, name: str) -> str:
    """Build a collision-resistant discriminator for a deployment template.

    The template's ``name`` alone will not do. Configs are keyed by workspace *and*
    name, so ``teamA/prod`` and ``teamB/prod`` share a name; and the readable part is
    length-capped, so two long names with a common prefix truncate together. Either
    way two distinct templates would map to one derived config -- the exact failure
    this discriminator exists to prevent.

    A short digest of the full ``workspace/name`` identity is appended, and the
    readable label gives up room for it, so the digest cannot be truncated away. The
    label is kept only so the resulting resource is recognisable to a human.
    """
    digest = hashlib.sha256(f"{workspace}/{name}".encode()).hexdigest()[:TEMPLATE_DIGEST_LEN]
    label = _sanitize_segment(name)[: MAX_DISCRIMINATOR_LEN - TEMPLATE_DIGEST_LEN - 1].strip("-")
    return f"{label}-{digest}" if label else digest


def sanitize_name(prefix: str, name: str, discriminator: str | None = None) -> str:
    """Build a deployment-safe name from a free-form model name.

    ``discriminator`` separates resources that belong to the same model but come
    from different sources -- two deployment templates targeting one trained model
    being the case that matters. Without it both would resolve to the same name and
    the second job would overwrite the first's config while its deployment kept
    serving the old version.

    The discriminator is budgeted for rather than appended, so it can never be
    truncated away: it is capped, then the model segment gives up whatever room is
    left. Two distinct discriminators therefore cannot collapse into one name, which
    is the property the separation depends on.

    The whole name is capped at ``MAX_RESOURCE_NAME_LEN`` so the deployments-plugin
    suffixes (longest: ``-weights``) and the ``-v{version}`` entity name still fit
    the 63-character entity-name limit.
    """
    model = _sanitize_segment(name)
    if discriminator is None:
        return f"{prefix}-{model}"[:MAX_RESOURCE_NAME_LEN].rstrip("-")

    tail = _sanitize_segment(discriminator)[:MAX_DISCRIMINATOR_LEN].strip("-")
    budget = MAX_RESOURCE_NAME_LEN - len(prefix) - len(tail) - 2  # two joining hyphens
    parts = [prefix, model[: max(budget, 0)], tail]
    joined = "-".join(part for part in parts if part)
    return re.sub(r"-+", "-", joined).strip("-")[:MAX_RESOURCE_NAME_LEN].rstrip("-")


class ModelEntityRunner:
    """Runner for creating (and optionally deploying) model entities."""

    def __init__(self, models: ModelsClient, files: FilesClient, job_ctx: NHXJobContext):
        self.models = models
        self.files = files
        self.job_ctx = job_ctx

    def _wait_for_spec(self, workspace: str, name: str) -> ModelEntity:
        """Poll until the model_spec task has populated the model's spec."""
        logger.info(f"Waiting for model_spec to populate spec on {workspace}/{name}")
        start = time.monotonic()

        while time.monotonic() - start < SPEC_POLL_TIMEOUT_SECONDS:
            try:
                target = self.models.get_model(name=name, workspace=workspace).data()
                spec = target.spec
                if spec is not None:
                    family = getattr(spec, "family", None)
                    base_num_parameters = getattr(spec, "base_num_parameters", None)
                    if family and base_num_parameters is not None:
                        logger.info(f"Spec populated on {workspace}/{name}")
                        return target
                    raise ModelEntityCreationError(
                        f"Model spec on {workspace}/{name} is missing required fields: "
                        "family and base_num_parameters must be set (typically by the "
                        "platform model_spec task). Verify the model checkpoint is valid "
                        "and in a supported format."
                    )
            except ModelEntityCreationError:
                raise
            except TRANSIENT_RETRYABLE_EXCEPTIONS as e:
                logger.warning(f"Transient error polling spec for {workspace}/{name}: {e}")
            time.sleep(SPEC_POLL_INTERVAL_SECONDS)

        raise ModelEntityCreationError(
            f"Timed out waiting for model spec on {workspace}/{name} "
            f"after {SPEC_POLL_TIMEOUT_SECONDS}s. The platform could not auto-detect the "
            f"model's specifications. Verify the model checkpoint is valid and in a supported format."
        )

    def get_model_entity(self, model_entity: str, fileset_workspace: str) -> ModelEntity:
        """Resolve ``"workspace/name"`` (or bare ``"name"``) to a ``ModelEntity``."""
        parts = model_entity.split("/")
        if len(parts) == 1 and parts[0]:
            me_workspace, me_name = fileset_workspace, parts[0]
        elif len(parts) == 2 and all(parts):
            me_workspace, me_name = parts[0], parts[1]
        else:
            raise ModelEntityCreationError(
                f"Invalid model entity reference '{model_entity}': expected 'name' or 'workspace/name'."
            )

        try:
            me = self.models.get_model(name=me_name, workspace=me_workspace).data()
        except NotFoundError as e:
            raise ModelEntityCreationError(f"Model entity {me_workspace}/{me_name} not found") from e

        return me

    def telemetry_model(self, config: ModelEntityTaskConfig) -> str | None:
        """Name the base model for usage telemetry without sending a workspace, entity or private repo name.

        A repo is named only when the Hub reported it as public and its publisher is on the public allowlist;
        the jobs service checks the publisher again.
        """
        try:
            base = self.get_model_entity(config.model_entity, config.fileset.workspace or self.job_ctx.workspace)
            if not base.fileset:
                return None
            ref = parse_entity_ref(base.fileset, base.workspace)
            storage = self.files.get_fileset(workspace=ref.workspace, name=ref.name).data().storage
        except Exception:
            logger.debug("Could not resolve the base model for usage telemetry", exc_info=True)
            return None
        if not isinstance(storage, (HuggingfaceStorageConfig, NGCStorageConfig)):
            return "local"
        # `private` is what the Hub told the Files service; unknown (None) is treated as private.
        if isinstance(storage, NGCStorageConfig) or storage.endpoint != _HF_HUB or storage.private is not False:
            return "other"
        # Job readers can see status details, so a repo outside the public publishers is never named there.
        return storage.repo_id if storage.repo_id.split("/", 1)[0].lower() in PUBLIC_MODEL_PUBLISHERS else "other"

    @retry(
        stop=stop_after_attempt(MAX_RETRIES),
        wait=wait_exponential(multiplier=2, min=INITIAL_BACKOFF_SECONDS, max=MAX_BACKOFF_SECONDS),
        retry=retry_if_exception_type(TRANSIENT_RETRYABLE_EXCEPTIONS),
        reraise=True,
    )
    def create_model_entity(self, config: ModelEntityTaskConfig) -> tuple[dict, ModelEntity]:
        """Create a model entity in the Models service."""
        output_workspace = config.workspace
        logger.info(f"Creating model entity: {output_workspace}/{config.name}")

        fileset_workspace = config.fileset.workspace or self.job_ctx.workspace
        fileset_ref = f"{fileset_workspace}/{config.fileset.name}"

        logger.info(f"Validating fileset exists: {fileset_workspace}/{config.fileset.name}")
        try:
            self.files.get_fileset(workspace=fileset_workspace, name=config.fileset.name)
            logger.info(f"Fileset validation successful: {fileset_workspace}/{config.fileset.name}")
        except TRANSIENT_RETRYABLE_EXCEPTIONS:
            raise
        except Exception as e:
            logger.error(f"Fileset validation failed: {fileset_workspace}/{config.fileset.name}")
            raise ModelEntityCreationError(
                f"Cannot create model entity: fileset '{fileset_workspace}/{config.fileset.name}' "
                "does not exist or is not accessible"
            ) from e

        base_me: ModelEntity = self.get_model_entity(config.model_entity, fileset_workspace)

        if config.peft is not None and config.peft.type == FinetuningType.LORA:
            return self._create_or_update_adapter(config, base_me, fileset_ref)
        return self._create_or_update_full_entity(config, fileset_ref, output_workspace)

    def _create_or_update_adapter(
        self,
        config: ModelEntityTaskConfig,
        base_me: ModelEntity,
        fileset_ref: str,
    ) -> tuple[dict, ModelEntity]:
        """Create or update a LoRA adapter for ``base_me``. Returns (result, base_me).

        The adapter is registered in the configured output workspace, which is where the
        job's FileSet lives and where callers look it up. The base model can be in any
        workspace, so it is passed as a qualified ``workspace/name`` reference rather than
        by nesting the adapter under the base model's workspace.
        """
        assert config.peft is not None
        adapter_workspace = config.workspace
        base_model_ref = f"{base_me.workspace}/{base_me.name}"
        try:
            output_me = self.models.create_adapter(
                workspace=adapter_workspace,
                body=CreateAdapterRequest(
                    name=config.name,
                    description=config.description,
                    fileset=fileset_ref,
                    finetuning_type=ModelsFinetuningType(config.peft.type.value),
                    lora_config=Lora(
                        alpha=config.peft.alpha,
                        rank=config.peft.rank,
                    ),
                    enabled=True,
                    model=base_model_ref,
                ),
            ).data()
            return output_me.model_dump(), base_me
        except ConflictError:
            logger.warning(
                f"Adapter {adapter_workspace}/{config.name} already exists for model "
                f"{base_model_ref}, updating with new fileset"
            )
            self._require_adapter_base_model(adapter_workspace, config.name, base_model_ref)
            try:
                output_me = self.models.update_adapter(
                    name=config.name,
                    workspace=adapter_workspace,
                    body=UpdateAdapterRequest(
                        fileset=fileset_ref,
                        description=config.description,
                        enabled=True,
                    ),
                ).data()
                logger.info(
                    f"Successfully updated adapter: {adapter_workspace}/{config.name} for base model {base_model_ref}"
                )
                return output_me.model_dump(), base_me
            except TRANSIENT_RETRYABLE_EXCEPTIONS:
                raise
            except Exception as update_error:
                logger.exception(
                    f"Failed to update existing adapter, {adapter_workspace}/{config.name}: {update_error}"
                )
                raise ModelEntityCreationError(
                    f"Adapter '{config.name}' already exists but update failed: {update_error}"
                ) from update_error
        except Exception as e:
            logger.exception(f"Failed to create model adapter: {e}")
            raise ModelEntityCreationError(f"Failed to create model adapter: {e}") from e

    def _require_adapter_base_model(self, workspace: str, name: str, base_model_ref: str) -> None:
        """Refuse to repoint an existing adapter that belongs to a different base model.

        A name conflict only means the adapter name is taken. Updating it would swap the
        fileset under whatever model it serves, so the existing adapter's canonical model
        reference must match ``base_model_ref`` first. A mismatch is raised as
        ``ModelEntityCreationError`` before anything is changed.
        """
        try:
            existing = self.models.get_adapter(workspace=workspace, name=name).data()
        except TRANSIENT_RETRYABLE_EXCEPTIONS:
            raise
        except Exception as lookup_error:
            logger.exception(f"Failed to look up existing adapter {workspace}/{name}: {lookup_error}")
            raise ModelEntityCreationError(
                f"Adapter '{name}' already exists but could not be inspected: {lookup_error}"
            ) from lookup_error

        existing_ref = existing.model
        if existing_ref and "/" not in existing_ref:
            existing_ref = f"{workspace}/{existing_ref}"
        if existing_ref != base_model_ref:
            raise ModelEntityCreationError(
                f"Adapter '{workspace}/{name}' already exists for model "
                f"'{existing.model or 'unknown'}', not '{base_model_ref}'; refusing to update it."
            )

    def _create_or_update_full_entity(
        self,
        config: ModelEntityTaskConfig,
        fileset_ref: str,
        workspace: str,
    ) -> tuple[dict, ModelEntity]:
        """Create or update a full / merged model entity. Returns (result, output_me)."""
        ft_type = config.peft.type.value if config.peft else FinetuningType.ALL_WEIGHTS.value

        create_request = CreateModelEntityRequest(
            name=config.name,
            description=config.description,
            fileset=fileset_ref,
            finetuning_type=ModelsFinetuningType(ft_type),
            trust_remote_code=config.trust_remote_code,
            base_model=config.base_model,
        )

        try:
            output_me = self.models.create_model(workspace=workspace, body=create_request).data()
            logger.info(f"Successfully created model entity: {output_me.workspace}/{output_me.name}")
            return output_me.model_dump(), output_me
        except ConflictError:
            logger.warning(f"Model entity already exists: {workspace}/{config.name}, updating existing model")
            try:
                update_request = UpdateModelEntityRequest(
                    description=config.description,
                    fileset=fileset_ref,
                    finetuning_type=ModelsFinetuningType(ft_type),
                    trust_remote_code=config.trust_remote_code,
                    base_model=config.base_model,
                )
                output_me = self.models.update_model(
                    name=config.name,
                    workspace=workspace,
                    body=update_request,
                ).data()
                logger.info(f"Successfully updated model entity: {output_me.workspace}/{output_me.name}")
                return output_me.model_dump(), output_me
            except TRANSIENT_RETRYABLE_EXCEPTIONS:
                raise
            except Exception as update_error:
                logger.exception(f"Failed to update existing model entity: {update_error}")
                raise ModelEntityCreationError(
                    f"Model entity '{config.name}' already exists and update failed: {update_error}"
                ) from update_error
        except Exception as e:
            logger.exception(f"Failed to create model entity: {e}")
            raise ModelEntityCreationError(f"Failed to create model entity: {e}") from e

    def launch_model(self, config: ModelEntityTaskConfig, me: ModelEntity) -> None:
        """Deploy a model entity after creation."""
        dc = config.deployment_config
        if dc is None:
            return

        is_lora = config.peft is not None and config.peft.type == FinetuningType.LORA
        # A LoRA-enabled deployment of the base hot-loads the adapter. One without LoRA
        # cannot, so a LoRA-enabled deployment is created alongside it.
        alongside_deployment: ModelDeployment | None = None
        if is_lora and (active := self._find_active_deployment(me)) is not None:
            active_config, alongside_deployment = active
            if active_config.model_spec.lora_enabled:
                return
            logger.info(
                f"Base model {me.workspace}/{me.name} is served by deployment "
                f"{me.workspace}/{alongside_deployment.name} without LoRA; "
                "creating a LoRA-enabled deployment alongside it"
            )

        if is_lora and isinstance(dc, DeploymentParams) and not dc.lora_enabled:
            logger.warning(f"Deployment requested but lora_enabled is false for a LoRA job: {dc}")
            return

        # Set when a template was bound: the derived config and its deployment are named
        # after the template as well as the model, so two templates aimed at one model
        # stay separate instead of overwriting each other.
        #
        # For a LoRA adapter, ``me`` is the *base* model, and its deployment is shared by
        # every adapter and every template, so it is not scoped per template. The
        # exception is a named config next to a base served without LoRA: scoping the
        # deployment to that config is what puts it alongside the existing one. Inline
        # parameters stay unscoped, so they update a deployment an earlier job created.
        discriminator: str | None = None

        if isinstance(dc, str):
            logger.info(f"Resolving deployment config reference: {dc}")
            referenced = self._resolve_config_ref(dc, me.workspace)
            unbound = is_unbound_deployment_config(referenced)
            if alongside_deployment is not None or (unbound and not is_lora):
                discriminator = template_discriminator(referenced.workspace, referenced.name)
            if unbound:
                deployment_config = self._bind_deployment_config(referenced, me, discriminator=discriminator)
            else:
                deployment_config = referenced
            logger.info(f"Using deployment config: {deployment_config.workspace}/{deployment_config.name}")
        else:
            deployment_config = self._create_deployment_config(dc, me)

        self._create_deployment(deployment_config, me, discriminator=discriminator)

    def _find_active_deployment(self, me: ModelEntity) -> tuple[ModelDeploymentConfig, ModelDeployment] | None:
        """Find an active deployment of the model entity, preferring one with LoRA enabled.

        A LoRA adapter hot-loads onto a LoRA-enabled deployment of its base model, so
        such a deployment is returned as soon as it is seen. One without LoRA is
        returned only when no LoRA-enabled deployment is active.

        Each deployment is judged by the config version it is pinned to, which is older
        than the listed (latest) version when the config was updated after deploying.
        """
        config_query = ListDeploymentConfigsQueryParams(
            filter=json.dumps({"model_entity_id": f"{me.workspace}/{me.name}"})
        )
        deployment_configs = self.models.list_deployment_configs(
            workspace=me.workspace,
            query_params=config_query,
        ).items()

        without_lora: tuple[ModelDeploymentConfig, ModelDeployment] | None = None
        for c in deployment_configs:
            deployment_query = ListDeploymentsQueryParams(
                filter=json.dumps({"config": c.name, "workspace": me.workspace})
            )
            deployments = self.models.list_deployments(
                workspace=me.workspace,
                query_params=deployment_query,
            ).items()
            for d in deployments:
                if d.status not in ACTIVE_DEPLOYMENT_STATUSES:
                    continue
                pinned = c
                if d.config_version != c.entity_version:
                    pinned = self.models.get_deployment_config_version(
                        workspace=me.workspace, config=c.name, name=str(d.config_version)
                    ).data()
                if pinned.model_spec.lora_enabled:
                    logger.info(
                        f"Active LoRA-enabled deployment (status={d.status}) exists for config {c.name}, skipping"
                    )
                    return pinned, d
                without_lora = without_lora or (pinned, d)

        return without_lora

    def _resolve_config_ref(self, config_ref: str, me_workspace: str) -> ModelDeploymentConfig:
        """Resolve a ``name`` or ``workspace/name`` reference to a ``ModelDeploymentConfig``."""
        parts = config_ref.split("/")
        if len(parts) == 2:
            workspace, name = parts[0], parts[1]
        elif len(parts) == 1:
            workspace, name = me_workspace, parts[0]
        else:
            raise ModelEntityCreationError(
                f"Invalid deployment config reference '{config_ref}': expected 'name' or 'workspace/name'"
            )

        try:
            return self.models.get_deployment_config(workspace=workspace, name=name).data()
        except Exception as e:
            raise ModelEntityCreationError(
                f"Failed to resolve deployment config '{config_ref}' in workspace '{workspace}': {e}"
            ) from e

    def _create_deployment_config(self, deploy_params: DeploymentParams, me: ModelEntity) -> ModelDeploymentConfig:
        """Create (or update) a ``ModelDeploymentConfig`` from inline parameters."""
        model_spec = ModelDeploymentConfigModelSpec(
            model_name=me.name,
            model_namespace=me.workspace,
            lora_enabled=deploy_params.lora_enabled,
        )
        executor_config = ContainerExecutorConfig(
            image_name=deploy_params.image_name,
            image_tag=deploy_params.image_tag,
            gpu=deploy_params.gpu,
            additional_envs=deploy_params.additional_envs,
            additional_args=deploy_params.additional_args,
        )
        # Unset keeps the executor default.
        if deploy_params.disk_size:
            executor_config.disk_size = deploy_params.disk_size

        if deploy_params.tool_call_config:
            model_spec.tool_call_config = ToolCallConfig.model_validate(
                deploy_params.tool_call_config.model_dump(exclude_none=True)
            )

        return self._create_or_update_config(
            me=me,
            engine=Engine(deploy_params.engine),
            model_spec=model_spec,
            executor_config=executor_config,
        )

    def _bind_deployment_config(
        self,
        template: ModelDeploymentConfig,
        me: ModelEntity,
        *,
        discriminator: str | None = None,
    ) -> ModelDeploymentConfig:
        """Derive a config that serves ``me`` from an unbound ``template``.

        The referenced config names no model, so deploying it verbatim would leave
        the deployment with no weights to resolve. Instead copy its engine, executor
        and serving options onto a config of our own and stamp this model onto it.

        A derived config is created rather than binding the template in place so the
        template stays reusable: the next job gets the same settings, pointed at its
        own trained model. ``model_entity_id`` is left for the models service to
        back-fill from the name/namespace pair, as it does for inline parameters.
        """
        model_spec = template.model_spec.model_copy(
            update={"model_name": me.name, "model_namespace": me.workspace},
        )
        return self._create_or_update_config(
            me=me,
            engine=template.engine,
            model_spec=model_spec,
            executor_config=template.executor_config,
            discriminator=discriminator,
        )

    def _create_or_update_config(
        self,
        *,
        me: ModelEntity,
        engine: Engine,
        model_spec: ModelDeploymentConfigModelSpec,
        executor_config: ContainerExecutorConfig,
        discriminator: str | None = None,
    ) -> ModelDeploymentConfig:
        """Create the auto-deploy config for ``me``, updating it if it already exists.

        ``discriminator`` scopes the name to the config's source; see ``sanitize_name``.
        """
        deployment_cfg_name = sanitize_name("sft-cfg", me.name, discriminator)
        try:
            return self.models.create_deployment_config(
                workspace=me.workspace,
                body=CreateModelDeploymentConfigRequest(
                    name=deployment_cfg_name,
                    engine=engine,
                    model_spec=model_spec,
                    executor_config=executor_config,
                ),
            ).data()
        except ConflictError:
            logger.info(f"Deployment config {me.workspace}/{deployment_cfg_name} already exists, updating")
            return self.models.update_deployment_config(
                workspace=me.workspace,
                name=deployment_cfg_name,
                body=UpdateModelDeploymentConfigRequest(
                    engine=engine,
                    model_spec=model_spec,
                    executor_config=executor_config,
                ),
            ).data()

    def _create_deployment(
        self,
        deployment_config: ModelDeploymentConfig,
        me: ModelEntity,
        *,
        discriminator: str | None = None,
    ) -> None:
        """Create a deployment from the given ``ModelDeploymentConfig``.

        The deployment carries the same ``discriminator`` as the config it serves.
        Naming it by model alone would defeat separating the configs: the second job
        would collide on the deployment and reuse the first one, which is pinned to
        the config version it was created with.
        """
        logger.info(f"Using deployment config: {deployment_config.workspace}/{deployment_config.name}")

        if not me.spec:
            _ = self._wait_for_spec(me.workspace, me.name)

        deployment_name = sanitize_name("sft-deploy", me.name, discriminator)
        try:
            deployment = self.models.create_deployment(
                workspace=deployment_config.workspace,
                body=CreateModelDeploymentRequest(
                    name=deployment_name,
                    config=deployment_config.name,
                ),
            ).data()
            logger.info(f"Deployment created: {deployment.workspace}/{deployment.name}")
        except ConflictError:
            # Re-running the same model and template updates the derived config, which
            # creates a new version. A deployment pins the version it was created with,
            # so simply reusing this one would keep serving the old engine and executor
            # settings and the template edit would silently not take effect. Repointing
            # restarts it, hence a warning.
            logger.warning(
                f"Deployment {deployment_config.workspace}/{deployment_name} already exists for model "
                f"{me.workspace}/{me.name}; updating it to deployment config {deployment_config.name} "
                "(latest version), which restarts it"
            )
            deployment = self.models.update_deployment(
                workspace=deployment_config.workspace,
                name=deployment_name,
                body=UpdateModelDeploymentRequest(config=deployment_config.name),
            ).data()

        deployment_status = self.models.get_deployment(
            workspace=deployment.workspace,
            name=deployment.name,
        ).data()
        logger.info(
            f"Deployment {deployment_status.workspace}/{deployment_status.name} status: {deployment_status.status}"
        )


def run(
    client: NemoClient | None = None,
    job_ctx: NHXJobContext | None = None,
    *,
    service_name: str,
) -> int:
    """Execute the model entity creation task."""
    job_ctx = job_ctx or NHXJobContext.from_env()

    client_owned = client is None
    try:
        client = client or get_task_nemo_client(service_name)
        progress_reporter = JobsServiceProgressReporter.create_progress_reporter(
            JobsClient.from_client(client), job_ctx
        )
        progress_reporter.update_progress(
            status=HelixJobStatus.ACTIVE, status_details={"phase": ModelEntityPhase.REGISTERING_MODEL}
        )
        runner = ModelEntityRunner(
            models=ModelsClient.from_client(client),
            files=FilesClient.from_client(client),
            job_ctx=job_ctx,
        )

        config = get_config(job_ctx.config_path)

        logger.info(
            "Starting model entity task: job_id=%s, name=%s, workspace=%s, fileset=%s/%s, deployment_configured=%s",
            job_ctx.job_id,
            config.name,
            config.workspace,
            config.fileset.workspace or job_ctx.workspace,
            config.fileset.name,
            config.deployment_config is not None,
        )
        logger.info(f"NeMo Helix service URL: {client.base_url}")

        # Resolve before the entity is written: a same-name update replaces the base model's fileset.
        telemetry_model = runner.telemetry_model(config)
        result, deploy_target = runner.create_model_entity(config)
        logger.info(f"Model entity creation complete: {result}")

        runner.launch_model(config, deploy_target)
        progress_reporter.update_progress(
            status=HelixJobStatus.COMPLETED,
            status_details={"phase": ModelEntityPhase.COMPLETED, "model": telemetry_model},
        )
        return 0

    except ModelEntityCreationError as e:
        logger.exception(f"Model entity creation failed: {e}")
        return 1
    except Exception as e:
        logger.exception(f"Model entity task failed: {e}")
        return 1
    finally:
        if client_owned and client is not None:
            client.close()
