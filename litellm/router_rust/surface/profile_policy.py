"""Account isolation and replay policies for the Rust router's host calls."""

import copy
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, NamedTuple

from pydantic import BaseModel, TypeAdapter

from litellm.litellm_core_utils.batch_utils import get_router_metadata_variable_name
from litellm.litellm_core_utils.prompt_templates.common_utils import request_contains_provider_resources
from litellm.litellm_core_utils.routing_common_utils import provider_for_generic_call
from litellm.llms.anthropic.oauth_policy import validate_anthropic_oauth_request_overrides
from litellm.responses.utils import ResponsesAPIRequestUtils
from litellm.router_api import RoutingContext
from litellm.router_utils.fallback_event_handlers import (
    creates_provider_scoped_resource,
    is_anthropic_oauth_managed_deployment,
    references_provider_scoped_resource,
    validate_anthropic_model_group_profiles,
    validate_chatgpt_model_group_profiles,
)
from litellm.router_utils.pre_call_checks.encrypted_content_affinity_check import EncryptedContentAffinityCheck
from litellm.types.router import Deployment, GenericLiteLLMParams

if TYPE_CHECKING:
    from litellm.llms.anthropic.native_transport import AnthropicNativeIdentity
    from litellm.router_rust.core import Resolved
    from litellm.router_rust.surface.registry import HostRegistry

_FALLBACK_HOP_ADAPTER: Final = TypeAdapter(Mapping[str, object])
_DEPLOYMENT_PARAMS_ADAPTER: Final[TypeAdapter[Mapping[str, object] | GenericLiteLLMParams]] = TypeAdapter(
    Mapping[str, object] | GenericLiteLLMParams
)
_DEPLOYMENTS_ADAPTER: Final[TypeAdapter[Sequence[Mapping[str, object]]]] = TypeAdapter(Sequence[Mapping[str, object]])
_CHATGPT_ATTEMPT_KEY: Final = "_chatgpt_profile_attempt"


class ChatGPTProfileAttempt(NamedTuple):
    boundary: str | None


class _ChatGPTPoolPolicy(NamedTuple):
    authorized_model_groups: frozenset[str]
    requires_account_affinity: bool


def _fallback_deployment_mapping(deployment: Deployment | Mapping[str, object]) -> Mapping[str, object]:
    return _FALLBACK_HOP_ADAPTER.validate_python(
        deployment.model_dump() if isinstance(deployment, Deployment) else deployment
    )


def _is_fallback_hop(request_kwargs: Mapping[str, object]) -> bool:
    depth: Final = request_kwargs.get("fallback_depth")
    return isinstance(depth, int) and depth > 0


class RustProfilePolicy:
    _hosted: Final["HostRegistry"]  # pyright: ignore[reportGeneralTypeIssues]  # RustCore initializes this mixin field
    _resolved: "Resolved"
    _ctx: Final[RoutingContext]  # pyright: ignore[reportGeneralTypeIssues]  # RustCore initializes this mixin field
    allow_chatgpt_cross_profile_fallback: bool
    chatgpt_profile_pool_model_groups: frozenset[str]

    @staticmethod
    def generic_provider_kwargs(deployment: Mapping[str, object], function_name: str | None) -> Mapping[str, object]:
        if function_name not in (
            "generic_api_call",
            "_ageneric_api_call_with_fallbacks",
            "_ageneric_api_call_with_fallbacks_helper",
            "_ageneric_api_call_with_fallbacks_responses_attempt",
            "_ageneric_api_call_with_fallbacks_anthropic_messages_attempt",
        ):
            return MappingProxyType({})
        provider: Final = provider_for_generic_call(
            _FALLBACK_HOP_ADAPTER.validate_python(deployment.get("litellm_params") or {})
        )
        return MappingProxyType({"custom_llm_provider": provider}) if provider is not None else MappingProxyType({})

    def deployment_replay_kwargs(
        self,
        deployment: Mapping[str, object],
        kwargs: Mapping[str, object],
        previous_deployment_id: str | None,
        previous_attempt: ChatGPTProfileAttempt | None,
        metadata_variable_name: str,
        function_name: str | None = None,
    ) -> Mapping[str, object]:
        effective_chatgpt_params: Final = self._effective_chatgpt_params(deployment, kwargs)
        selected_chatgpt_boundary: Final = EncryptedContentAffinityCheck.chatgpt_authentication_boundary(
            effective_chatgpt_params
        )
        chatgpt_replay: Final = self._chatgpt_profile_replay_kwargs(
            deployment, kwargs, previous_deployment_id, previous_attempt, function_name
        )
        if selected_chatgpt_boundary is None and not chatgpt_replay:
            self._strip_reasoning_on_fallback(deployment, kwargs, previous_deployment_id)
        compatible_history: Final = (
            self._chatgpt_compatible_history_kwargs(deployment, kwargs, function_name)
            if selected_chatgpt_boundary is not None and not chatgpt_replay
            else MappingProxyType[str, object]({})
        )
        current_model_info: Final = kwargs.get("model_info")
        parsed_model_info: Final = _FALLBACK_HOP_ADAPTER.validate_python(
            current_model_info.model_dump() if isinstance(current_model_info, BaseModel) else current_model_info
        )
        metadata: Final = _FALLBACK_HOP_ADAPTER.validate_python(kwargs.get(metadata_variable_name) or {})
        attempt_model_info: Final = MappingProxyType(
            {**parsed_model_info, _CHATGPT_ATTEMPT_KEY: ChatGPTProfileAttempt(selected_chatgpt_boundary)}
        )
        return MappingProxyType(
            {
                **chatgpt_replay,
                **compatible_history,
                "model_info": dict(attempt_model_info),
                metadata_variable_name: {**metadata, "model_info": dict(attempt_model_info)},
            }
        )

    def _chatgpt_compatible_history_kwargs(
        self, deployment: Mapping[str, object], kwargs: Mapping[str, object], function_name: str | None
    ) -> Mapping[str, object]:
        history: Final = MappingProxyType(
            {key: copy.deepcopy(kwargs[key]) for key in ("input", "messages") if key in kwargs}
        )
        EncryptedContentAffinityCheck.strip_reasoning_the_targets_cannot_decrypt(
            self._ctx,
            history.get("input"),
            history.get("messages"),
            (self._effective_chatgpt_replay_deployment(deployment, kwargs),),
            unmarked_origin=None,
            preserve_unmarked_reasoning=(
                not self.allow_chatgpt_cross_profile_fallback
                and not self._chatgpt_group_has_multiple_account_boundaries(deployment, kwargs, function_name)
            ),
        )
        return history if any(history[key] != kwargs[key] for key in history) else MappingProxyType({})

    def _chatgpt_profile_replay_kwargs(
        self,
        deployment: Mapping[str, object],
        kwargs: Mapping[str, object],
        previous_deployment_id: str | None,
        previous_attempt: ChatGPTProfileAttempt | None = None,
        function_name: str | None = None,
    ) -> Mapping[str, object]:
        target_boundary: Final = EncryptedContentAffinityCheck.chatgpt_authentication_boundary(
            self._effective_chatgpt_params(deployment, kwargs)
        )
        previous_response_id: Final = kwargs.get("previous_response_id")
        response_origin: Final = (
            ResponsesAPIRequestUtils.decode_responses_api_response_id(previous_response_id)
            if isinstance(previous_response_id, str)
            else None
        )
        response_origin_id: Final = response_origin.get("model_id") if response_origin is not None else None
        origin_ids: Final = tuple(
            model_id for model_id in (response_origin_id, previous_deployment_id) if model_id is not None
        )
        origin_boundaries: Final = (
            (previous_attempt.boundary,)
            if previous_attempt is not None
            else tuple(self._chatgpt_boundary_for_deployment_id(model_id) for model_id in origin_ids)
        )
        leaving_chatgpt: Final = target_boundary is None and (
            previous_attempt.boundary is not None
            if previous_attempt is not None
            else any(boundary is not None for boundary in origin_boundaries)
            or (response_origin is not None and response_origin.get("custom_llm_provider") == "chatgpt")
        )
        unmarked_pool_origin: Final = (
            response_origin_id is None
            and (response_origin is None or response_origin.get("custom_llm_provider") is None)
            and previous_attempt is None
            and self._chatgpt_group_has_multiple_account_boundaries(deployment, kwargs, function_name)
            and (bool(previous_response_id) or self._chatgpt_request_has_undecryptable_reasoning(deployment, kwargs))
        )
        if target_boundary is None and not leaving_chatgpt and not unmarked_pool_origin:
            return MappingProxyType({})
        if (
            not unmarked_pool_origin
            and not leaving_chatgpt
            and not any(boundary != target_boundary for boundary in origin_boundaries)
        ):
            return MappingProxyType({})
        if self._chatgpt_request_references_provider_resources(kwargs):
            raise ValueError("ChatGPT requests with account-owned resources cannot change authentication profiles")
        replay_history: Final = MappingProxyType(
            {key: copy.deepcopy(kwargs[key]) for key in ("input", "messages") if key in kwargs}
        )
        EncryptedContentAffinityCheck.strip_reasoning_the_targets_cannot_decrypt(
            self._ctx,
            replay_history.get("input"),
            replay_history.get("messages"),
            (self._effective_chatgpt_replay_deployment(deployment, kwargs),),
            unmarked_origin=(
                response_origin_id or previous_deployment_id
                if previous_attempt is None and not unmarked_pool_origin
                else None
            ),
        )
        response_account_matches_target: Final = (
            target_boundary is not None
            and response_origin_id is not None
            and self._chatgpt_boundary_for_deployment_id(response_origin_id) == target_boundary
        )
        return MappingProxyType(
            {
                **replay_history,
                "previous_response_id": previous_response_id if response_account_matches_target else None,
            }
        )

    def _chatgpt_request_has_undecryptable_reasoning(
        self, deployment: Mapping[str, object], kwargs: Mapping[str, object]
    ) -> bool:
        history: Final = MappingProxyType(
            {key: copy.deepcopy(kwargs[key]) for key in ("input", "messages") if key in kwargs}
        )
        EncryptedContentAffinityCheck.strip_reasoning_the_targets_cannot_decrypt(
            self._ctx,
            history.get("input"),
            history.get("messages"),
            (self._effective_chatgpt_replay_deployment(deployment, kwargs),),
            unmarked_origin=None,
        )
        return any(history[key] != kwargs[key] for key in history)

    def _chatgpt_group_has_multiple_account_boundaries(
        self, deployment: Mapping[str, object], kwargs: Mapping[str, object], function_name: str | None
    ) -> bool:
        model_group: Final = deployment.get("model_name")
        if not isinstance(model_group, str):
            return False
        boundaries: Final = frozenset(
            EncryptedContentAffinityCheck.chatgpt_authentication_boundary(
                self._effective_chatgpt_params(
                    _fallback_deployment_mapping(candidate),
                    MappingProxyType({**kwargs, **self.generic_provider_kwargs(candidate, function_name)}),
                )
            )
            for candidate in _DEPLOYMENTS_ADAPTER.validate_python(
                self._hosted._core_get_model_list_of_routed_group(model_group)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]  # the core validates its host registry result
            )
        )
        return len(boundaries) > 1 and any(boundary is not None for boundary in boundaries)

    @staticmethod
    def _effective_chatgpt_params(
        deployment: Mapping[str, object], kwargs: Mapping[str, object]
    ) -> Mapping[str, object]:
        raw_params: Final = _DEPLOYMENT_PARAMS_ADAPTER.validate_python(deployment.get("litellm_params") or {})
        params: Final = (
            _FALLBACK_HOP_ADAPTER.validate_python(raw_params)
            if isinstance(raw_params, Mapping)
            else _FALLBACK_HOP_ADAPTER.validate_python(raw_params.model_dump(exclude_none=True))
        )
        overrides: Final = MappingProxyType(
            {
                key: kwargs[key]
                for key in ("chatgpt_auth_profile", "chatgpt_token_dir", "chatgpt_auth_file", "custom_llm_provider")
                if key in kwargs
            }
        )
        generic_provider: Final = RustProfilePolicy.generic_provider_kwargs(
            deployment, getattr(kwargs.get("original_function"), "__name__", None)
        )
        return MappingProxyType({**params, **overrides, **generic_provider})

    @staticmethod
    def _effective_chatgpt_replay_deployment(
        deployment: Mapping[str, object], kwargs: Mapping[str, object]
    ) -> Mapping[str, object]:
        effective_params: Final = RustProfilePolicy._effective_chatgpt_params(deployment, kwargs)
        raw_nominal_params: Final = _DEPLOYMENT_PARAMS_ADAPTER.validate_python(deployment.get("litellm_params") or {})
        nominal_params: Final = (
            _FALLBACK_HOP_ADAPTER.validate_python(raw_nominal_params)
            if isinstance(raw_nominal_params, Mapping)
            else _FALLBACK_HOP_ADAPTER.validate_python(raw_nominal_params.model_dump(exclude_none=True))
        )
        matching_boundary: Final = EncryptedContentAffinityCheck.chatgpt_authentication_boundary(
            effective_params
        ) == EncryptedContentAffinityCheck.chatgpt_authentication_boundary(nominal_params)
        return MappingProxyType(
            {
                **deployment,
                "litellm_params": effective_params,
                "model_info": deployment.get("model_info") if matching_boundary else {},
            }
        )

    def _chatgpt_boundary_for_deployment_id(self, model_id: str) -> str | None:
        origin: Final = self._hosted._core_get_deployment(model_id=model_id)  # pyright: ignore[reportPrivateUsage]  # the core reads its own host registry
        if origin is None:
            return None
        return EncryptedContentAffinityCheck.chatgpt_authentication_boundary(
            _FALLBACK_HOP_ADAPTER.validate_python(origin.litellm_params.model_dump(exclude_none=True))
        )

    def _strip_reasoning_on_fallback(
        self,
        deployment: Mapping[str, object],
        kwargs: Mapping[str, object],
        deployment_that_just_failed: str | None,
    ) -> None:
        if _is_fallback_hop(kwargs):
            EncryptedContentAffinityCheck.strip_reasoning_the_targets_cannot_decrypt(
                self._ctx,
                kwargs.get("input"),
                kwargs.get("messages"),
                (deployment,),
                unmarked_origin=deployment_that_just_failed,
            )

    _ANTHROPIC_OAUTH_PARAMS: Final[frozenset[str]] = frozenset(
        {
            "use_anthropic_oauth",
            "anthropic_auth_profile",
            "anthropic_token_dir",
            "anthropic_credential_mode",
            "anthropic_oauth_compatibility",
            "anthropic_execution_mode",
        }
    )

    _ANTHROPIC_OAUTH_CREDENTIAL_PARAMS: Final[frozenset[str]] = frozenset(
        {
            "api_key",
            "api_base",
            "base_url",
            "custom_llm_provider",
            "client",
            "litellm_credential_name",
            "anthropic_token_store",
            "token_store",
            "anthropic_authenticator",
            "authorization",
            "x-api-key",
        }
    )

    _ANTHROPIC_OAUTH_MAPPING_ADAPTER: Final[TypeAdapter[Mapping[str, object]]] = TypeAdapter(Mapping[str, object])

    @staticmethod
    def native_sdk_deployment_identity(
        request_params: Mapping[str, object], model_info: Mapping[str, object]
    ) -> "AnthropicNativeIdentity":
        from litellm.llms.anthropic.common_utils import AnthropicError
        from litellm.llms.anthropic.native_transport import NATIVE_IDENTITY_FIELD, AnthropicNativeIdentity

        identity: Final = request_params.get(NATIVE_IDENTITY_FIELD)
        deployment: Final = model_info.get("id")
        if not isinstance(identity, AnthropicNativeIdentity) or not isinstance(deployment, str):
            raise AnthropicError(401, "The native SDK requires an authenticated server owner and deployment")
        return AnthropicNativeIdentity(identity.owner, deployment)

    @staticmethod
    def anthropic_oauth_request_params(
        deployment_params: Mapping[str, object], request_params: Mapping[str, object]
    ) -> Mapping[str, object]:
        from litellm.llms.anthropic.native_transport import NATIVE_IDENTITY_FIELD, is_anthropic_native_sdk

        managed: Final = deployment_params.get("use_anthropic_oauth") is True
        validate_anthropic_oauth_request_overrides(request_params, deployment_params)
        native: Final = is_anthropic_native_sdk(deployment_params)
        from litellm.llms.anthropic.oauth_policy import is_anthropic_native_client

        native_client: Final = is_anthropic_native_client(deployment_params)
        native_cache_controls: Final[Mapping[str, object]] = (
            MappingProxyType({"caching": False, "cache": MappingProxyType({"no-cache": True, "no-store": True})})
            if native or native_client
            else MappingProxyType({})
        )
        controls: Final[Mapping[str, object]] = MappingProxyType(
            {
                "use_anthropic_oauth": managed,
                "anthropic_auth_profile": deployment_params.get("anthropic_auth_profile") or "default",
                "anthropic_token_dir": deployment_params.get("anthropic_token_dir"),
                "anthropic_credential_mode": deployment_params.get("anthropic_credential_mode"),
                "anthropic_oauth_compatibility": deployment_params.get("anthropic_oauth_compatibility"),
                "anthropic_execution_mode": deployment_params.get("anthropic_execution_mode"),
                **native_cache_controls,
            }
        )
        extra_body: Final = request_params.get("extra_body")
        parsed_extra_body: Final[Mapping[str, object] | None] = (
            RustProfilePolicy._ANTHROPIC_OAUTH_MAPPING_ADAPTER.validate_python(extra_body)
            if isinstance(extra_body, Mapping)
            else None
        )
        carriers: Final = (request_params, parsed_extra_body)
        if not managed and not any(
            carrier is not None
            and (not RustProfilePolicy._ANTHROPIC_OAUTH_PARAMS.isdisjoint(carrier) or NATIVE_IDENTITY_FIELD in carrier)
            for carrier in carriers
        ):
            return request_params
        stripped: Final[frozenset[str]] = (
            RustProfilePolicy._ANTHROPIC_OAUTH_PARAMS
            | (RustProfilePolicy._ANTHROPIC_OAUTH_CREDENTIAL_PARAMS if managed else frozenset[str]())
            | (frozenset({"cache", "caching"}) if native or native_client else frozenset({NATIVE_IDENTITY_FIELD}))
        )
        sanitized: Final = RustProfilePolicy._anthropic_oauth_strip_carrier(request_params, stripped, managed)
        nested: Final[Mapping[str, object]] = (
            MappingProxyType(
                {
                    "extra_body": dict(
                        RustProfilePolicy._anthropic_oauth_strip_carrier(parsed_extra_body, stripped, managed)
                    )
                }
            )
            if parsed_extra_body is not None
            else MappingProxyType({})
        )
        if not managed:
            return MappingProxyType({**sanitized, **nested})
        return MappingProxyType(
            {
                **sanitized,
                **nested,
                **controls,
                "api_key": None,
                "api_base": deployment_params.get("api_base"),
                "custom_llm_provider": deployment_params.get("custom_llm_provider") or "anthropic",
                "client": None,
                "disable_fallbacks": True,
                "fallbacks": None,
                "context_window_fallbacks": None,
                "content_policy_fallbacks": None,
                "default_fallbacks": None,
            }
        )

    @staticmethod
    def _anthropic_oauth_strip_carrier(
        carrier: Mapping[str, object], stripped: frozenset[str], managed: bool
    ) -> Mapping[str, object]:
        auth_headers: Final = frozenset({"authorization", "x-api-key", "api-key", "x-litellm-api-key"})
        return MappingProxyType(
            {
                key: (
                    {
                        header: value
                        for header, value in RustProfilePolicy._ANTHROPIC_OAUTH_MAPPING_ADAPTER.validate_python(
                            item
                        ).items()
                        if header.lower() not in auth_headers
                    }
                    if managed and key in ("headers", "extra_headers") and isinstance(item, Mapping)
                    else item
                )
                for key, item in carrier.items()
                if key not in stripped
            }
        )

    def anthropic_oauth_model_group_is_managed(self, model_group: str | None) -> bool:
        if model_group is None:
            return False
        deployments: Final = self._hosted._core_get_model_list(model_name=model_group) or ()  # pyright: ignore[reportPrivateUsage]  # the core reads its own host registry
        if deployments:
            return any(is_anthropic_oauth_managed_deployment(deployment) for deployment in deployments)
        deployment: Final = self._hosted._core_get_deployment(model_id=model_group)  # pyright: ignore[reportPrivateUsage]  # the core reads its own host registry
        if deployment is not None:
            return deployment.litellm_params.use_anthropic_oauth is True
        return self._resolved.default_deployment is not None and is_anthropic_oauth_managed_deployment(
            _FALLBACK_HOP_ADAPTER.validate_python(self._resolved.default_deployment)
        )

    def _chatgpt_pool_policy_for_request(
        self, request_kwargs: object, *, messages: object = None, request_input: object = None
    ) -> _ChatGPTPoolPolicy:
        parsed_kwargs: Final = _FALLBACK_HOP_ADAPTER.validate_python(request_kwargs or {})
        default_params: Final = self._chatgpt_default_params()
        effective_kwargs: Final = MappingProxyType({**default_params, **parsed_kwargs})
        requires_account_affinity: Final = (
            references_provider_scoped_resource(effective_kwargs)
            or creates_provider_scoped_resource(effective_kwargs)
            or request_contains_provider_resources(
                messages=messages if messages is not None else effective_kwargs.get("messages"),
                request_input=request_input if request_input is not None else effective_kwargs.get("input"),
                tools=effective_kwargs.get("tools"),
                conversation=effective_kwargs.get("conversation"),
                prompt=effective_kwargs.get("prompt"),
            )
        )
        return _ChatGPTPoolPolicy(
            frozenset() if requires_account_affinity else self.chatgpt_profile_pool_model_groups,
            requires_account_affinity,
        )

    @staticmethod
    def _chatgpt_request_references_provider_resources(kwargs: Mapping[str, object]) -> bool:
        return request_contains_provider_resources(
            messages=kwargs.get("messages"),
            request_input=kwargs.get("input"),
            tools=kwargs.get("tools"),
            conversation=kwargs.get("conversation"),
            prompt=kwargs.get("prompt"),
        )

    def _chatgpt_default_params(self) -> Mapping[str, object]:
        return _FALLBACK_HOP_ADAPTER.validate_python(self._resolved.default_litellm_params)

    def chatgpt_effective_fallback_changes_account(
        self,
        source_model_group: str,
        target_model_group: str | None,
        target_overrides: Mapping[str, object],
        request_kwargs: Mapping[str, object],
    ) -> bool:
        if target_model_group is None:
            return True
        if source_model_group == target_model_group and source_model_group in self.chatgpt_profile_pool_model_groups:
            return False
        default_params: Final = self._chatgpt_default_params()
        effective_kwargs: Final = MappingProxyType({**default_params, **request_kwargs, **target_overrides})
        metadata_key: Final = get_router_metadata_variable_name(
            function_name=getattr(request_kwargs.get("original_function"), "__name__", None)
        )
        metadata: Final = _FALLBACK_HOP_ADAPTER.validate_python(request_kwargs.get(metadata_key) or {})
        model_info: Final = _FALLBACK_HOP_ADAPTER.validate_python(metadata.get("model_info") or {})
        previous_attempt: Final = model_info.get(_CHATGPT_ATTEMPT_KEY)
        source_boundaries: Final = (
            (frozenset((previous_attempt.boundary,)) if previous_attempt.boundary is not None else frozenset[str]())
            if isinstance(previous_attempt, ChatGPTProfileAttempt)
            else self._chatgpt_effective_group_boundaries(
                source_model_group, MappingProxyType({**default_params, **request_kwargs})
            )
        )
        target_boundaries: Final = self._chatgpt_effective_group_boundaries(target_model_group, effective_kwargs)
        if not source_boundaries and not target_boundaries:
            return False
        return len(source_boundaries) != 1 or source_boundaries != target_boundaries

    def _chatgpt_effective_group_boundaries(
        self, model_group: str, effective_kwargs: Mapping[str, object]
    ) -> frozenset[str]:
        deployments: Final = self._hosted._core_get_model_list(model_name=model_group) or ()  # pyright: ignore[reportPrivateUsage]  # the core reads its own host registry
        return frozenset(
            boundary
            for deployment in deployments
            if (
                boundary := EncryptedContentAffinityCheck.chatgpt_authentication_boundary(
                    self._effective_chatgpt_params(_fallback_deployment_mapping(deployment), effective_kwargs)
                )
            )
            is not None
        )

    def _validate_profile_selection(
        self, model: str, request: Mapping[str, object], *, messages: object = None, request_input: object = None
    ) -> None:
        resolved_model: Final = self._hosted._core_get_model_from_alias(model) or model  # pyright: ignore[reportPrivateUsage]  # the core reads its own host registry
        deployments: Final = _DEPLOYMENTS_ADAPTER.validate_python(
            self._hosted._core_get_model_list_of_routed_group(resolved_model) or ()  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]  # the core validates its host registry result
        )
        policy: Final = self._chatgpt_pool_policy_for_request(request, messages=messages, request_input=request_input)
        validate_chatgpt_model_group_profiles(
            deployments,
            resolved_model,
            policy.authorized_model_groups,
            requires_account_affinity=policy.requires_account_affinity,
        )
        validate_anthropic_model_group_profiles(deployments, model)
