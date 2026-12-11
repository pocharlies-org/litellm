import logging
from collections.abc import Callable
from typing import Final, TypeAlias

import pytest
from staticduo_litellm.compatibility.mcp_events import notify_lazymcp_oauth_changed, notify_lazymcp_toolset_changed

LOGGER: Final = logging.getLogger("staticduo.test.mcp_events")
Notifier: TypeAlias = Callable[..., None]


class _Invalidated(BaseException):
    pass


def _raising(error: BaseException) -> Callable[[], None]:
    def invalidate() -> None:
        raise error

    return invalidate


def _logged(caplog: pytest.LogCaptureFixture) -> tuple[tuple[int, str], ...]:
    return tuple((record.levelno, record.getMessage()) for record in caplog.records if record.name == LOGGER.name)


@pytest.mark.parametrize("notify", [notify_lazymcp_toolset_changed, notify_lazymcp_oauth_changed])
def test_each_notifier_reaches_the_catalog(notify: Notifier) -> None:
    with pytest.raises(_Invalidated):
        notify(invalidate=_raising(_Invalidated()), logger=LOGGER)


@pytest.mark.parametrize("notify", [notify_lazymcp_toolset_changed, notify_lazymcp_oauth_changed])
def test_each_notifier_is_silent_when_the_catalog_evicts(notify: Notifier, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER.name):
        notify(invalidate=lambda: None, logger=LOGGER)

    assert _logged(caplog) == ()


@pytest.mark.parametrize("error", [ImportError("extension missing"), RuntimeError("cache closed")])
def test_toolset_notifier_absorbs_import_and_runtime_errors_at_debug(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER.name):
        notify_lazymcp_toolset_changed(invalidate=_raising(error), logger=LOGGER)

    assert _logged(caplog) == ((logging.DEBUG, f"invalidate_toolset_cache: failed to evict LazyMCP entries: {error}"),)


def test_toolset_notifier_leaves_other_errors_to_the_caller(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER.name), pytest.raises(ValueError, match="bad entry"):
        notify_lazymcp_toolset_changed(invalidate=_raising(ValueError("bad entry")), logger=LOGGER)

    assert _logged(caplog) == ()


@pytest.mark.parametrize("error", [ValueError("bad entry"), RuntimeError("cache closed"), ImportError("gone")])
def test_oauth_notifier_absorbs_every_exception_at_warning(error: Exception, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER.name):
        notify_lazymcp_oauth_changed(invalidate=_raising(error), logger=LOGGER)

    assert _logged(caplog) == (
        (logging.WARNING, f"Failed to invalidate LazyMCP catalog after MCP OAuth update: {error}"),
    )
