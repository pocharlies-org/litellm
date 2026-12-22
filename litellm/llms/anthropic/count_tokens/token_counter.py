"""
Anthropic Token Counter implementation using the CountTokens API.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Protocol

from pydantic import JsonValue, TypeAdapter

import litellm
from litellm._logging import verbose_logger
from litellm.exceptions import AuthenticationError
from litellm.litellm_core_utils.asyncify import asyncify
from litellm.litellm_core_utils.core_helpers import drops_unsupported_params
from litellm.llms.anthropic import oauth_policy
from litellm.llms.anthropic.count_tokens.handler import AnthropicCountTokensHandler
from litellm.llms.anthropic.count_tokens.transformation import (
    COUNT_TOKEN_OPTION_NAMES,
    AnthropicCountFields,
    ChatCountTranslationError,
    anthropic_count_fields,
    malformed_message_error,
    messages_count_options,
)
from litellm.llms.base_llm.base_utils import (
    BaseTokenCounter,
    deployment_timeout,
)
from litellm.types.utils import CountContextManagement, LlmProviders, TokenCountMessagesFormat, TokenCountResponse

# Global handler instance - reuse across all token counting requests
anthropic_count_tokens_handler: Final = AnthropicCountTokensHandler()


def optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


_COUNT_PARAMS: Final = TypeAdapter(Mapping[str, object])
_COUNT_MESSAGES: Final = TypeAdapter(list[dict[str, JsonValue]])
_COUNT_STRING: Final[TypeAdapter[str | None]] = TypeAdapter(str | None)
_COUNT_TOTAL: Final = TypeAdapter(int)
_COUNT_OPTIONS: Final = TypeAdapter(Mapping[str, JsonValue])
_EMPTY_COUNT_PARAMS: Final[Mapping[str, object]] = MappingProxyType({})


class AnthropicCountUpstream(Protocol):
    @property
    def provider(self) -> str: ...

    async def auth_header_and_api_base(
        self, litellm_params: Mapping[str, object], model: str, client_oauth_token: str | None
    ) -> tuple[Mapping[str, str] | None, str | None]: ...


@dataclass(frozen=True, slots=True)
class AnthropicApiCountUpstream:
    @property
    def provider(self) -> str:
        return LlmProviders.ANTHROPIC.value

    async def auth_header_and_api_base(
        self, litellm_params: Mapping[str, object], model: str, client_oauth_token: str | None
    ) -> tuple[Mapping[str, str] | None, str | None]:
        from litellm.llms.anthropic.common_utils import AnthropicModelInfo

        api_base: Final = optional_str(litellm_params.get("api_base"))
        configured_auth_header: Final = await AnthropicModelInfo.aget_auth_header(
            api_key=optional_str(litellm_params.get("api_key")) or litellm.anthropic_key or litellm.api_key,
            api_base=api_base,
            litellm_params=litellm_params,
            allow_workload_identity=True,
        )
        if configured_auth_header is not None or client_oauth_token is None:
            return configured_auth_header, api_base
        return AnthropicModelInfo.get_auth_header(api_key=client_oauth_token, api_base=api_base), api_base


ANTHROPIC_API_COUNT_UPSTREAM: Final = AnthropicApiCountUpstream()


class AnthropicTokenCounter(BaseTokenCounter):
    """Token counter implementation for Anthropic provider using the CountTokens API."""

    def __init__(
        self,
        client_oauth_token: str | None = None,
        upstream: AnthropicCountUpstream = ANTHROPIC_API_COUNT_UPSTREAM,
    ) -> None:
        self.client_oauth_token: Final = client_oauth_token
        self._upstream: Final = upstream

    def with_client_oauth_token(self, client_oauth_token: str) -> "AnthropicTokenCounter":
        return AnthropicTokenCounter(client_oauth_token=client_oauth_token, upstream=self._upstream)

    def should_use_token_counting_api(
        self,
        custom_llm_provider: str | None = None,
    ) -> bool:
        return custom_llm_provider == self._upstream.provider

    async def count_tokens(
        self,
        model_to_use: str,
        messages: Sequence[Mapping[str, JsonValue]] | None,
        contents: Sequence[Mapping[str, object]] | None,
        deployment: Mapping[str, object] | None = None,
        request_model: str = "",
        tools: Sequence[Mapping[str, JsonValue]] | None = None,
        system: JsonValue = None,
        messages_format: TokenCountMessagesFormat = "anthropic",
        output_format: JsonValue = None,
        context_management: CountContextManagement | None = None,
        chat_params: Mapping[str, JsonValue] = MappingProxyType({}),
        count_options: Mapping[str, JsonValue] = MappingProxyType({}),
    ) -> TokenCountResponse | None:
        """
        Count tokens using Anthropic's CountTokens API.

        Args:
            model_to_use: The model identifier
            messages: The messages to count tokens for
            contents: Alternative content format (not used for Anthropic)
            deployment: Deployment configuration containing litellm_params
            request_model: The original request model name

        Returns:
            TokenCountResponse with token count, or None if counting fails
        """
        litellm_params: Final = _COUNT_PARAMS.validate_python(
            deployment.get("litellm_params", _EMPTY_COUNT_PARAMS) if deployment else _EMPTY_COUNT_PARAMS
        )
        managed: Final = oauth_policy.is_anthropic_oauth_managed(litellm_params)
        if not messages and not managed:
            return None
        if messages is None:
            return TokenCountResponse(
                total_tokens=0,
                request_model=request_model,
                model_used=model_to_use,
                tokenizer_type="anthropic_api",
                error=True,
                error_message="Managed Anthropic token counting requires messages",
                status_code=400,
            )

        from litellm.llms.anthropic.chat.transformation import AnthropicConfig
        from litellm.llms.anthropic.messages.native.transformation import AnthropicMessagesConfig

        match translated := await anthropic_count_fields(
            model_to_use, messages, system, tools, messages_format, AnthropicConfig(), chat_params
        ):
            case ChatCountTranslationError():
                return translated.response(request_model, model_to_use, "anthropic_api")
            case AnthropicCountFields():
                return await self._count(
                    model_to_use=model_to_use,
                    messages=translated.messages,
                    litellm_params=litellm_params,
                    request_model=request_model,
                    tools=translated.tools,
                    system=translated.system,
                    count_options=translated.options,
                    context_management=context_management,
                )
            case None:
                pass

        if (malformed := malformed_message_error(messages)) is not None:
            return malformed.response(request_model, model_to_use, "anthropic_api")

        match options := await asyncify(messages_count_options)(
            AnthropicMessagesConfig(),
            model_to_use,
            messages,
            count_options,
            litellm_params,
        ):
            case ChatCountTranslationError():
                return options.response(request_model, model_to_use, "anthropic_api")
            case _:
                return await self._count(
                    model_to_use=model_to_use,
                    messages=messages,
                    litellm_params=litellm_params,
                    request_model=request_model,
                    tools=tools,
                    system=system,
                    count_options=options,
                    context_management=context_management,
                )

    async def _count(
        self,
        model_to_use: str,
        messages: Sequence[Mapping[str, JsonValue]],
        litellm_params: Mapping[str, object],
        request_model: str,
        tools: Sequence[Mapping[str, JsonValue]] | None,
        system: JsonValue,
        count_options: Mapping[str, JsonValue],
        context_management: CountContextManagement | None,
    ) -> TokenCountResponse | None:
        from litellm.llms.anthropic.common_utils import AnthropicError, AnthropicModelInfo

        managed: Final = oauth_policy.is_anthropic_oauth_managed(litellm_params)

        try:
            from litellm.llms.anthropic.native_transport import is_anthropic_native_sdk

            if oauth_policy.is_anthropic_native_client(litellm_params):
                raise AnthropicError(400, "Native Claude Code profiles require /v1/messages/count_tokens")
            native: Final = is_anthropic_native_sdk(litellm_params)
            api_base: Final = _COUNT_STRING.validate_python(litellm_params.get("api_base"), strict=True)
            managed_token: Final = (
                None if native else oauth_policy.resolve_anthropic_oauth_access_token(litellm_params, api_base=api_base)
            )
            configured_auth_header: Final = (
                MappingProxyType({})
                if native
                else await AnthropicModelInfo.aget_auth_header(
                    api_key=managed_token
                    if managed
                    else _COUNT_STRING.validate_python(
                        litellm_params.get("api_key") or litellm.anthropic_key or litellm.api_key, strict=True
                    ),
                    api_base=api_base,
                    litellm_params=litellm_params,
                    allow_workload_identity=not managed,
                )
            )
            auth_header: Final = (
                configured_auth_header
                if configured_auth_header is not None or self.client_oauth_token is None
                else AnthropicModelInfo.get_auth_header(api_key=self.client_oauth_token, api_base=api_base)
            )
            if auth_header is None:
                if managed:
                    raise AnthropicError(401, "No managed Anthropic OAuth credential available for token counting")
                return TokenCountResponse(
                    total_tokens=0,
                    request_model=request_model,
                    model_used=model_to_use,
                    tokenizer_type="anthropic_api",
                    error=True,
                    error_message=(
                        f"No Anthropic API key is set for model {request_model or model_to_use}, so tokens can't be "
                        "counted. Set api_key on the deployment or ANTHROPIC_API_KEY in the proxy environment."
                    ),
                    status_code=401,
                )
            optional_params: Final = _COUNT_OPTIONS.validate_python(
                MappingProxyType(
                    {key: value for key, value in litellm_params.items() if key in COUNT_TOKEN_OPTION_NAMES}
                )
            )
            result: Final = await anthropic_count_tokens_handler.handle_count_tokens_request(
                model=model_to_use,
                messages=_COUNT_MESSAGES.validate_python(messages),
                auth_header=auth_header,
                api_base=api_base,
                tools=_COUNT_MESSAGES.validate_python(tools) if tools is not None else None,
                system=oauth_policy.apply_anthropic_oauth_system(system, litellm_params),
                optional_params={**optional_params, **count_options},
                native_params=litellm_params if native else None,
                context_management=context_management.spec if context_management is not None else None,
                drop_params=drops_unsupported_params(litellm_params.get("drop_params")),
                timeout=deployment_timeout(litellm_params),
            )
            if result is not None:
                return TokenCountResponse(
                    total_tokens=_COUNT_TOTAL.validate_python(result.get("input_tokens", 0), strict=True),
                    request_model=request_model,
                    model_used=model_to_use,
                    tokenizer_type="anthropic_api",
                    original_response=result,
                )
        except (AnthropicError, AuthenticationError) as e:
            verbose_logger.warning("Anthropic CountTokens API error: status=%s, message=%s", e.status_code, e.message)
            return TokenCountResponse(
                total_tokens=0,
                request_model=request_model,
                model_used=model_to_use,
                tokenizer_type="anthropic_api",
                error=True,
                error_message=e.message,
                status_code=e.status_code,
            )
        except Exception as e:
            verbose_logger.warning("Error calling Anthropic CountTokens API: %s", e)
            return TokenCountResponse(
                total_tokens=0,
                request_model=request_model,
                model_used=model_to_use,
                tokenizer_type="anthropic_api",
                error=True,
                error_message=str(e),
                status_code=500,
            )
