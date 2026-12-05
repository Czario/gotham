"""Isolation guards that make the suite hermetic.

* :func:`install_network_guard` — any socket connection to a non-loopback
  address raises :class:`NetworkBlocked`.  Loopback stays open for fakes and
  testcontainers; Unix sockets stay open for the Docker daemon.
* :func:`install_provider_guard` — real LLM SDK calls (LangChain OpenAI/Ollama
  chat models, google-genai) raise :class:`RealProviderCallBlocked` instead of
  retrying against the network.  Fakes from ``tests.support.fake_llm`` are
  unaffected.

Tests marked ``requires_network`` or ``live`` opt out (see tests/conftest.py).
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any


class NetworkBlocked(RuntimeError):
    pass


class RealProviderCallBlocked(RuntimeError):
    pass


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_create_connection = socket.create_connection
_enabled = {"network": True}


def _is_loopback(host: Any) -> bool:
    if host in ("localhost", "", None):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return str(host).endswith(".localhost")


def _check(address: Any) -> None:
    if not _enabled["network"]:
        return
    if isinstance(address, (str, bytes)):  # AF_UNIX
        return
    host = address[0] if isinstance(address, tuple) and address else address
    if not _is_loopback(host):
        raise NetworkBlocked(
            f"test tried to open a network connection to {address!r}; "
            "use a fake, or mark the test requires_network / live"
        )


def _guarded_connect(self, address):  # type: ignore[no-untyped-def]
    _check(address)
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):  # type: ignore[no-untyped-def]
    _check(address)
    return _real_connect_ex(self, address)


def _guarded_create_connection(address, *args, **kwargs):  # type: ignore[no-untyped-def]
    _check(address)
    return _real_create_connection(address, *args, **kwargs)


def install_network_guard() -> None:
    socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
    socket.create_connection = _guarded_create_connection  # type: ignore[assignment]


def set_network_allowed(allowed: bool) -> None:
    _enabled["network"] = not allowed


def _blocked(*_: Any, **__: Any) -> Any:
    raise RealProviderCallBlocked(
        "a test reached a real LLM provider SDK; inject a fake "
        "(tests.support.fake_llm) or mark the test live"
    )


PROVIDER_TARGETS = [
    ("langchain_openai.chat_models.base", "BaseChatOpenAI", "_generate"),
    ("langchain_openai.chat_models.base", "BaseChatOpenAI", "_agenerate"),
    ("langchain_openai.chat_models.base", "BaseChatOpenAI", "_stream"),
    ("langchain_ollama.chat_models", "ChatOllama", "_generate"),
    ("langchain_ollama.chat_models", "ChatOllama", "_agenerate"),
    ("google.genai.models", "Models", "generate_content"),
]


def provider_patches() -> list[tuple[Any, str]]:
    """Return ``(class, attribute)`` pairs to replace with the blocker."""
    import importlib

    out = []
    for mod_name, cls_name, attr in PROVIDER_TARGETS:
        try:
            cls = getattr(importlib.import_module(mod_name), cls_name)
        except Exception:  # noqa: BLE001 - SDK not installed
            continue
        if hasattr(cls, attr):
            out.append((cls, attr))
    return out


def blocker() -> Any:
    return _blocked
