# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from typing import List, Optional, Type, cast

import yaml
from fastapi import HTTPException, Request, status
from nemoguardrails import Guardrails
from nemoguardrails.rails.llm.options import GenerationLog, GenerationResponse, RailType
from nhx.guardrails.app.constants import X_MODEL_AUTHORIZATION_HEADER
from nhx.guardrails.app.handlers.utils import (
    _text_only_messages,
    get_main_model_from_config,
    get_main_model_from_rails_config,
    get_merged_custom_headers_token,
    get_model_config_object,
    get_rail_types_from_config,
    get_rails_name_from_config,
    run_check_async,
    run_generate_async,
    set_main_model_merged_custom_headers_into_context,
    to_internal_rails_config,
)
from nhx.guardrails.app.schemas.utils.generation_options import (
    get_activated_rails_logging_options,
    is_activated_rails_logging_enabled,
    update_generation_options,
)
from nhx.guardrails.app.schemas.utils.request_converters import convert_check_request_to_guardrails
from nhx.guardrails.app.schemas.utils.response_transformers import (
    create_guardrail_check_response_from_generation_response,
)
from nhx.guardrails.app.services.rails.engine import RailsEngine, create_rails_engine, retire_rails_engine, uses_iorails
from nhx.guardrails.app.services.rails.service import RailsService
from nhx.guardrails.app.services.rails.tool_rails import (
    create_tool_rails_engine,
    has_tool_rails,
    latest_tool_calls,
    run_tool_check,
    tool_rail_flows,
    tool_results_conversation,
    without_tool_traffic,
)
from nhx.guardrails.app.services.utils import normalize_config_ids
from nhx.guardrails.app.utils.config_utils import configure_rails_config
from nhx.guardrails.app.utils.context_utils import (
    set_http_request_uid_into_context,
    set_main_model_into_context,
    set_x_model_auth_token_into_context,
)
from nhx.guardrails.app.utils.hash_utils import compute_token_headers_hash
from nhx.guardrails.app.utils.platform_request_headers import publish_downstream_request_headers
from nhx.guardrails.config import settings
from nhx.guardrails.entities.values._private import RailsConfig
from nhx.guardrails.entities.values.check import GuardrailCheckRequest, GuardrailCheckResponse

log = logging.getLogger(__name__)


class CheckRequestHandler:
    """Handle an incoming request.

    Forwards the request to the guardrail layer and returns the response.

    TODO: There's a lot of duplication between CheckRequestHandler and CompletionRequestHandler.
      To fix.
    """

    def __init__(
        self,
        rails_service: RailsService,
        request: Request,
        request_body: GuardrailCheckRequest,
        response_model: Type[GuardrailCheckResponse],
        workspace: str,
    ):
        self.request_body = request_body
        self.llm_rails = None
        # True when this request built its own engine (inline config) and must shut it down.
        self._inline_engine = False
        # The IORails engine for the config's tool rails, when it has any (see services.rails.tool_rails).
        self._tool_engine: Optional[Guardrails] = None
        self.response_model = response_model
        self.request = request
        self.body = None
        self.workspace = workspace

        self._rails_service = rails_service
        self.body = convert_check_request_to_guardrails(self.request_body)

        # The current exception ...
        self.current_rails_exceptions = None

        self.current_activated_rails_logging_options = None

    async def handle_request(self):
        try:
            return await self._handle_request()
        finally:
            self._retire_inline_engine()

    def _retire_inline_engine(self) -> None:
        """Shut down the engines an inline config built for this request; registry engines are shared."""
        if self._inline_engine:
            if self.llm_rails is not None:
                retire_rails_engine(self.llm_rails)
            if self._tool_engine is not None:
                retire_rails_engine(self._tool_engine)
        self._inline_engine = False

    async def _handle_request(self):
        self.set_api_request_headers()
        self.ensure_request_id()
        await self.set_custom_headers()
        token = self.record_auth_token_in_context()

        messages = self._get_messages(self.body)
        try:
            config_ids, config = self.get_guardrails_config()
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e

        if config_ids:
            log.info("Got request for config(s) %s", config_ids)

            self.llm_rails = await self.instantiate_llm_rails(config_ids, token)
            if has_tool_rails(self.llm_rails.config):
                # The registry builds tool-rails engines with create_tool_rails_engine, always on IORails.
                self._tool_engine = cast(
                    Guardrails, await self.instantiate_llm_rails(config_ids, token, tool_rails=True)
                )

            self.current_activated_rails_logging_options = get_activated_rails_logging_options(
                self.request_body.guardrails
            )
            # We need to set if we are dealing with input/output/both rails.
            rail_type_options = get_rail_types_from_config(self.llm_rails.config)  # type: ignore

            log_options = {
                "log": {
                    **self.request_body.guardrails.options.log.model_dump(exclude_unset=True, exclude_defaults=True),
                    "activated_rails": True,
                }
            }

            combined_rails_options = {**rail_type_options, **log_options}

            self.request_body.guardrails = update_generation_options(
                self.request_body.guardrails,
                options=combined_rails_options,  # type: ignore
            )

            # as we have updated the options
            # TODO: change to
            # self.body = body_to_guardrails(self.request.body)

            self.body = convert_check_request_to_guardrails(self.request_body)

            # we enable exceptions here so that we do not override the cache
            self.current_rails_exceptions = self.llm_rails.config.enable_rails_exceptions
            self.llm_rails.config.enable_rails_exceptions = True

        elif config:
            log.debug("No config_id provided in the request")
            config_content = self.request_body.guardrails.config.model_dump(exclude_unset=True)

            yaml_content = yaml.dump(config_content)

            rails_config = RailsConfig.from_content(yaml_content=yaml_content)

            self.current_activated_rails_logging_options = get_activated_rails_logging_options(
                self.request_body.guardrails
            )

            # Ensure that the request_model is the same as the model in the passed config
            # get the main model name
            main_model_name = self.request_body.model
            model_config = get_model_config_object(
                schema_type=type(self.request_body),
                model_name=main_model_name,
                type="main",
            )
            rails_config = configure_rails_config(rails_config, model_config)

            # Set the main model into context so we can extract relevant information (ex. base URL) at inference time
            main_model = get_main_model_from_rails_config(rails_config)
            set_main_model_into_context(main_model)

            rail_type_options = get_rail_types_from_config(rails_config)

            log_options = {"log": {"activated_rails": True}}

            combined_rails_options = {**rail_type_options, **log_options}

            self.request_body.guardrails = update_generation_options(
                self.request_body.guardrails,
                options=combined_rails_options,  # type: ignore
            )

            self.body = convert_check_request_to_guardrails(self.request_body)

            try:
                self.llm_rails = create_rails_engine(to_internal_rails_config(rails_config))
            except Exception as e:
                log.error(
                    f"Failed to instantiate LLMRails instance for config {config_ids} and model {main_model_name}"
                )
                raise e

            self._inline_engine = True
            internal_config = self.llm_rails.config
            if has_tool_rails(internal_config):
                self._tool_engine = await asyncio.to_thread(create_tool_rails_engine, internal_config)

            # if we get here then the `enable_rails_exceptions` is set to True
            # so we must control it in the `handle_normal` method
            self.current_rails_exceptions = self.llm_rails.config.enable_rails_exceptions

            # we enable exceptions here so that we do not override the cache
            self.llm_rails.config.enable_rails_exceptions = True

        else:
            raise ValueError("No config_id or config provided in the request")

        if self.llm_rails is None:
            raise ValueError("The LLMRails, the rails entry point, is not instantiated.")

        set_main_model_merged_custom_headers_into_context(get_main_model_from_config(self.llm_rails.config.models))

        result = await self._handle_non_streaming(messages=messages)
        return result

    async def _run_tool_check(
        self, rail_type: RailType, messages: Optional[List[dict]]
    ) -> Optional[GenerationResponse]:
        """Run the config's ``tool_call`` or ``tool_result`` rails when the messages carry that traffic."""
        engine = self._tool_engine
        if engine is None or not tool_rail_flows(engine.config, rail_type):
            return None
        checked = (
            tool_results_conversation(messages or [])
            if rail_type is RailType.TOOL_RESULT
            else latest_tool_calls(messages or [])
        )
        if checked is None:
            return None
        return await run_tool_check(
            engine,
            engine.config,
            rail_type,
            _text_only_messages(checked),
            self.request_body.tools,
        )

    async def _run_rails(self, messages: Optional[List[dict]], rail_types: List[str]) -> GenerationResponse:
        """Run the config's ``rail_types`` (input, output or both) over ``messages`` on the main engine."""
        if uses_iorails(self.llm_rails):
            # IORails' generate_async always calls the main model and judges its reply, not the
            # supplied messages. A check must judge the supplied messages as they are.
            return await run_check_async(
                self.llm_rails,
                messages=messages,
                rail_types=rail_types,
                state=self.body.state,
            )
        options = {**self.body.options.model_dump(exclude_unset=True), "rails": rail_types}
        return await run_generate_async(
            self.llm_rails,
            # LLMRails skips its input rails when the history holds tool traffic; the tool rails check
            # that traffic instead.
            messages=without_tool_traffic(messages) if messages else messages,
            options=options,
            state=self.body.state,
        )

    async def _handle_non_streaming(
        self,
        messages: Optional[List[dict]] = None,
    ) -> GuardrailCheckResponse:
        try:
            return await self._run_checks(messages)
        finally:
            # Rail exceptions were switched on for this check; put the cached engine back as it was.
            self.llm_rails.config.enable_rails_exceptions = self.current_rails_exceptions

    async def _run_checks(self, messages: Optional[List[dict]]) -> GuardrailCheckResponse:
        """Run the config's rails in the order the library runs them: tool results, input, tool calls, output.

        A block stops the check there, like a blocked input rail stops the output rails.
        """
        config = self.llm_rails.config
        rail_types = get_rail_types_from_config(config)["rails"]
        phases: List[tuple] = []

        tool_result_res = await self._run_tool_check(RailType.TOOL_RESULT, messages)
        if tool_result_res is not None:
            phases.append((tool_result_res, self._tool_flows(RailType.TOOL_RESULT)))
            if _is_blocked(tool_result_res):
                return self._combined_check_response(phases, tool_result_res)

        if not self._checks_tool_calls(messages):
            # No tool calls to check between them, so the input and output rails run together as before.
            res = await self._run_rails(messages, rail_types)
            phases.append((res, get_rails_name_from_config(config)))
            return self._combined_check_response(phases, res)

        decisive: Optional[GenerationResponse] = None
        if "input" in rail_types:
            decisive = await self._run_rails(messages, ["input"])
            phases.append((decisive, list(config.rails.input.flows)))
            if _is_blocked(decisive):
                return self._combined_check_response(phases, decisive)

        tool_call_res = await self._run_tool_check(RailType.TOOL_CALL, messages)
        if tool_call_res is not None:
            phases.append((tool_call_res, self._tool_flows(RailType.TOOL_CALL)))
            if _is_blocked(tool_call_res):
                return self._combined_check_response(phases, tool_call_res)

        # Output rails read the assistant's text; a turn that only calls tools has none.
        if "output" in rail_types and (messages or [{}])[-1].get("content"):
            decisive = await self._run_rails(messages, ["output"])
            phases.append((decisive, list(config.rails.output.flows)))

        return self._combined_check_response(phases, decisive or tool_call_res or _empty_response())

    def _checks_tool_calls(self, messages: Optional[List[dict]]) -> bool:
        engine = self._tool_engine
        return (
            engine is not None
            and bool(tool_rail_flows(engine.config, RailType.TOOL_CALL))
            and latest_tool_calls(messages or []) is not None
        )

    async def instantiate_llm_rails(
        self, config_ids, token, enable_rails_exceptions: bool = True, *, tool_rails: bool = False
    ) -> RailsEngine:
        # get the main model name
        model_name = self.request_body.model

        # generate the request model: type of the llm model to be used
        # specially for nim engine
        model_config = get_model_config_object(
            schema_type=type(self.request_body),
            model_name=model_name,
            type="main",
        )

        # we use the token hash to get the rails instance
        # we use the merged token and custom headers as one of the parts of the cache key for the rails instance
        req_headers_cache_key = compute_token_headers_hash(get_merged_custom_headers_token(token))

        llm_rails = await self._rails_service.get_rails(
            config_ids=config_ids,
            model=model_config,
            req_headers_cache_key=req_headers_cache_key,
            tool_rails=tool_rails,
        )

        if llm_rails is None:
            log.error("Failed to instantiate llm_rails")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to instantiate llm_rails",
            )
        return llm_rails

    def _tool_flows(self, rail_type: RailType) -> List[str]:
        return tool_rail_flows(self._tool_engine.config, rail_type) if self._tool_engine is not None else []

    def _combined_check_response(
        self,
        phases: List[tuple],
        response_from: GenerationResponse,
    ) -> GuardrailCheckResponse:
        """One check response for every rail that ran, in the order they ran.

        ``phases`` pairs each run's result with the rail names it covers. The content and any
        exception come from ``response_from``, the run that decided the outcome.
        """
        activated_rails = [rail for res, _ in phases if res.log for rail in res.log.activated_rails]
        rail_names = list(dict.fromkeys(name for _, names in phases for name in names))
        base_log = response_from.log or GenerationLog()
        combined = response_from.model_copy(
            update={"log": base_log.model_copy(update={"activated_rails": activated_rails})}
        )
        exclude_activated_rails_options = not is_activated_rails_logging_enabled(
            self.current_activated_rails_logging_options
        )
        return create_guardrail_check_response_from_generation_response(
            combined,
            rails=rail_names,
            exclude_activated_rails_options=exclude_activated_rails_options,
        )

    def _get_messages(self, body):
        messages = getattr(body, "messages", None)
        return messages

    def set_api_request_headers(self):
        api_request_headers = settings.api_request_headers
        api_request_headers.set(self.request.headers)

    def ensure_request_id(self):
        request_id = self.request.state.request_id
        if not request_id:
            log.error("Request ID not set in the request, middleware is not working")
        set_http_request_uid_into_context(request_id)

    async def set_custom_headers(self):
        # Caller and trace headers propagate to every model. Platform auth is stored
        # separately and attached only when the model URL is the platform endpoint.
        await publish_downstream_request_headers(self._get_custom_headers())

    def _get_custom_headers(self) -> dict:
        """Extract and return all headers that start with 'x' or 'X', excluding 'X-Model-Authorization'."""
        custom_headers = {
            k: v
            for k, v in self.request.headers.items()
            if k.lower().startswith("x-") and k.lower() != X_MODEL_AUTHORIZATION_HEADER.lower()
        }
        return custom_headers

    def record_auth_token_in_context(self):
        """Records the authorization token in the async context.

        This will be used later on, when making the actual request
        """
        token = self._get_auth_token()
        if token:
            set_x_model_auth_token_into_context(token)
        return token

    def _get_auth_token(self) -> str | None:
        """Extract the authorization token from the request headers if present.

        Returns:
            str | None: The authorization token if found, otherwise None.
        """

        token = None
        model_auth_header = self.request.headers.get("X-Model-Authorization")
        if model_auth_header:
            token = model_auth_header
        return token

    def auth(self):
        token = self._get_auth_token()

        # Set the API key for the request
        if token:
            set_x_model_auth_token_into_context(token)

        return token

    def get_guardrails_config(self):
        config_ids = getattr(self.request_body.guardrails, "config_ids", None)
        config = getattr(self.request_body.guardrails, "config", None)
        if config_ids:
            config_ids = normalize_config_ids(config_ids, default_workspace=self.workspace)
        return config_ids, config


def _empty_response() -> GenerationResponse:
    return GenerationResponse(response=[{"role": "assistant", "content": ""}], log=GenerationLog(activated_rails=[]))


def _is_blocked(response: GenerationResponse) -> bool:
    return bool(response.log and any(rail.stop for rail in response.log.activated_rails))
