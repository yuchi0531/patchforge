"""Lazy bridge to the service/worker layer.

``backend/app/services/`` and ``backend/app/worker/`` are implemented in
parallel by another workstream.  The API never imports them at import time: it
asks the bridge, which

* resolves each candidate dotted path defensively (``ImportError`` ->
  service not available),
* calls the first available function, retrying with a signature-adapted
  keyword mapping (so ``scan_once(session)`` also works as
  ``scan_once(session=session)`` and keyword-only helpers can receive a
  ``paths`` object),
* awaits coroutine results (API endpoints are sync functions running in
  Starlette's threadpool, so ``asyncio.run`` is safe there),
* never raises: the caller gets a :class:`ServiceCall` and responds with a
  documented fallback.

That keeps ``pytest backend/tests/test_api.py`` green when the services layer
is absent, and transparent once it exists.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import inspect
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

logger = logging.getLogger("patchforge.bridge")

MAX_DETAIL = 1500


@dataclass
class ServiceCall:
    ok: bool = False
    value: Any = None
    error: str | None = None
    target: str | None = None
    tried: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return self.target is not None

    def dump(self) -> dict[str, Any]:
        return {
            "service_available": self.target is not None,
            "service": self.target,
            "detail": self.error,
        }


def resolve(dotted: str) -> Any | None:
    """Resolve ``module.attr`` or return ``None`` when it is not usable."""
    module_name, _, attribute = dotted.rpartition(".")
    if not module_name:
        return None
    try:
        module = importlib.import_module(module_name)
    except Exception:  # ImportError, SyntaxError, runtime import errors
        return None
    target = getattr(module, attribute, None)
    return target if callable(target) else None


def available(candidates: Sequence[str]) -> bool:
    return any(resolve(dotted) is not None for dotted in candidates)


def _format_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:MAX_DETAIL]


def _run(result: Any) -> Any:
    if not inspect.isawaitable(result):
        return result
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(result)
    raise RuntimeError("cannot await a service coroutine inside a running event loop")


def _map_positional(target: Any, args: tuple, kwargs: dict) -> dict | None:
    """Map positional arguments onto parameter names (keyword-only friendly)."""
    try:
        signature = inspect.signature(target)
    except (TypeError, ValueError):
        return None
    parameter_names: list[str] = []
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            return None  # cannot be passed by name
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            parameter_names.append(parameter.name)
        elif parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            return None
    if len(args) > len(parameter_names):
        return None
    mapped = dict(kwargs)
    for name, value in zip(parameter_names, args):
        mapped.setdefault(name, value)
    return mapped


def _attempts(target: Any, args: tuple, kwargs: dict) -> list[tuple[tuple, dict]]:
    attempts: list[tuple[tuple, dict]] = []
    seen: set[tuple] = set()

    def add(call_args: tuple, call_kwargs: dict) -> None:
        key = (len(call_args), tuple(sorted(call_kwargs)), tuple(id(v) for v in call_args))
        if key in seen:
            return
        seen.add(key)
        attempts.append((call_args, call_kwargs))

    add(args, kwargs)
    if args:
        add(args[1:], kwargs)
    mapped = _map_positional(target, args, kwargs)
    if mapped is not None:
        add((), mapped)
    add((), kwargs)
    if args or kwargs:
        add((), {})
    return attempts


def call(candidates: Sequence[str], *args: Any, **kwargs: Any) -> ServiceCall:
    """Call the first resolvable service function; never raises."""
    tried: list[str] = []
    first_target: str | None = None
    last_error: str | None = None
    for dotted in candidates:
        target = resolve(dotted)
        tried.append(dotted)
        if target is None:
            continue
        if first_target is None:
            first_target = dotted
        for call_args, call_kwargs in _attempts(target, args, kwargs):
            try:
                value = _run(target(*call_args, **call_kwargs))
            except TypeError as exc:
                last_error = _format_error(exc)
                continue
            except Exception as exc:  # noqa: BLE001 - reported to the caller
                logger.warning("service %s failed: %s", dotted, exc)
                return ServiceCall(ok=False, error=_format_error(exc), target=dotted, tried=tried)
            return ServiceCall(ok=True, value=value, target=dotted, tried=tried)
    return ServiceCall(ok=False, error=last_error, target=first_target, tried=tried)


async def async_call(candidates: Sequence[str], *args: Any, **kwargs: Any) -> ServiceCall:
    """Like :func:`call`, but awaitable-safe from inside a running event loop."""
    tried: list[str] = []
    first_target: str | None = None
    last_error: str | None = None
    for dotted in candidates:
        target = resolve(dotted)
        tried.append(dotted)
        if target is None:
            continue
        if first_target is None:
            first_target = dotted
        for call_args, call_kwargs in _attempts(target, args, kwargs):
            try:
                value = target(*call_args, **call_kwargs)
                if inspect.isawaitable(value):
                    value = await value
            except TypeError as exc:
                last_error = _format_error(exc)
                continue
            except Exception as exc:  # noqa: BLE001 - reported to the caller
                logger.warning("service %s failed: %s", dotted, exc)
                return ServiceCall(ok=False, error=_format_error(exc), target=dotted, tried=tried)
            return ServiceCall(ok=True, value=value, target=dotted, tried=tried)
    return ServiceCall(ok=False, error=last_error, target=first_target, tried=tried)


def as_dict(value: Any) -> dict:
    """Normalise service results (dataclass / ``to_dict`` / mapping)."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            payload = to_dict()
        except Exception:  # noqa: BLE001
            return {}
        return payload if isinstance(payload, dict) else {}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            return dataclasses.asdict(value)
        except Exception:  # noqa: BLE001
            return {}
    return {}


def service_paths(settings: Any) -> Any | None:
    """Build the services-layer ``Paths`` object from API settings (duck typed)."""
    if settings is None:
        return None
    paths_cls = resolve("app.services.paths.Paths")
    if paths_cls is None:
        return None
    try:
        return paths_cls(data=Path(getattr(settings, "data_dir", "data")))
    except Exception:  # noqa: BLE001
        return None


def inventory() -> dict[str, bool]:
    """Which service modules exist (shown in settings/dashboard payloads)."""
    modules = {
        "sources": "app.services.sources",
        "acquisition": "app.services.acquisition",
        "patcher": "app.services.patcher",
        "publisher": "app.services.publisher",
        "scheduler": "app.services.scheduler",
        "fdroid": "app.services.fdroid",
        "worker_main": "app.worker.main",
        "worker_queue": "app.worker.queue",
    }
    result: dict[str, bool] = {}
    for label, module_name in modules.items():
        try:
            importlib.import_module(module_name)
        except Exception:
            result[label] = False
        else:
            result[label] = True
    return result
