"""A shared MCP session owns its SDK event loop, handshake and in-flight operations."""

from __future__ import annotations

import threading
import time
from concurrent.futures import TimeoutError as FutureTimeout
from functools import cached_property
from typing import TYPE_CHECKING

import virgo
from virgo.ai.validate import valid_schema
from virgo.diagnostics import safe_text
from virgo.execution import HostContext

from .config import (
    MCPCallCancelled,
    MCPConnectionError,
    _config_fingerprint,
    _secrets,
    _StdioEndpoint,
    _URLEndpoint,
    _validate_config,
    tool_name,
)
from .transport import _StdioTransport, _url_transport

if TYPE_CHECKING:
    from mcp import ClientSession, types


MAX_TOOL_PAGES = 100


class _Connection:
    """One shared session. Its loop thread owns and unwinds the SDK contexts."""

    def __init__(self, name: str, config: dict, context: HostContext, *, signal=None):
        self.name = name
        self.config = _validate_config(config)
        endpoint = self.config.endpoint
        self.fingerprint = _config_fingerprint(endpoint)
        self._secrets = _secrets(config)
        self._stdio = _StdioTransport(endpoint, context) if isinstance(endpoint, _StdioEndpoint) else None
        self.tools: list = []
        self.supports_resources = False
        self.error: BaseException | None = None
        self.inflight = 0
        self.retired = False
        self._closed = False
        self._lock = threading.Lock()
        self._launch_signal = signal
        self._cancel = threading.Event()
        self._ready = threading.Event()
        self._done = threading.Event()
        self._session: ClientSession | None = None
        self._thread = None
        self._loop = None
        self._owner = None
        self._stop = None

    def _run(self):
        import asyncio

        try:
            with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
                runner.run(self._serve())
        finally:
            self._ready.set()
            self._done.set()

    def _disconnected(self, error):
        if not self._closed and self.error is None:
            self.error = error
            self._stop.set()
            if not self._ready.is_set():
                self._owner.cancel()

    async def _serve(self) -> None:
        import asyncio

        try:
            self._loop = asyncio.get_running_loop()
            self._owner = asyncio.current_task()
            self._stop = asyncio.Event()
            if self._cancelled():
                return
            from mcp import ClientSession, types

            client_info = types.Implementation(name="virgo", version=virgo.__version__)
            if self._stdio:
                transport = self._stdio.open(self.name, self._cancel, self._disconnected)
            else:
                transport = _url_transport(self.config, self._secrets, self._disconnected)
            async with transport as session_args:
                session = ClientSession(**session_args, client_info=client_info)
                async with session:
                    handshake = await session.initialize()
                    self.supports_resources = handshake.capabilities.resources is not None
                    if handshake.capabilities.tools is not None:
                        self.tools = await self._list_tools(session)
                    if self.error:
                        raise self.error
                    self._session = session
                    self._ready.set()
                    await self._stop.wait()
        except BaseException as error:
            if self.error is None:
                while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
                    error = error.exceptions[0]
                self.error = error

    @staticmethod
    async def _list_tools(session: ClientSession) -> list:
        from mcp.types import PaginatedRequestParams

        tools: list = []
        cursor = None
        for _ in range(MAX_TOOL_PAGES):
            params = PaginatedRequestParams(cursor=cursor) if cursor else None
            page = await session.list_tools(params=params)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                return tools
        raise MCPConnectionError("tools/list exceeded the pagination limit")

    def _cancelled(self) -> bool:
        return self._cancel.is_set() or (self._launch_signal is not None and self._launch_signal.is_set())

    def connect(self, timeout: float | None = None) -> None:
        wait_timeout = self.config.timeout if timeout is None else timeout
        try:
            with self._lock:
                if self._closed or self._cancelled():
                    raise MCPCallCancelled(f"{self.name}: connection cancelled before start")
                self._thread = threading.Thread(target=self._run, daemon=True, name=f"mcp-{self.name}")
                self._thread.start()
            deadline = time.monotonic() + wait_timeout
            while not self._ready.wait(0.05):
                if self._cancelled():
                    self._cancel.set()
                    raise MCPCallCancelled(f"{self.name}: connection cancelled during initialization")
                if time.monotonic() >= deadline:
                    self._cancel.set()
                    raise MCPConnectionError(
                        f"handshake timed out after {wait_timeout:g}s",
                        stderr=self.stderr_tail(),
                        boundary=self.boundary,
                    )
            if self._closed or self._cancelled():
                raise MCPCallCancelled(f"{self.name}: connection cancelled during initialization")
            # Never accept a server that errored or exited even if tools were already listed.
            if not self.ready:
                cause = self.error or MCPConnectionError("MCP server exited during initialization")
                self.close()
                stderr = self.stderr_tail()
                detail = safe_text(cause, secrets=self._secrets)
                if stderr:
                    detail += f"\n{stderr}"
                raise MCPConnectionError(detail, stderr=stderr, boundary=self.boundary)
        except BaseException:
            self.close()
            raise
        finally:
            self._launch_signal = None

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def ready(self) -> bool:
        """The handshake finished and the transport has not exited or closed."""
        if self._session is None or self.error is not None or self._closed or self._done.is_set():
            return False
        return self._stdio is None or self._stdio.running

    @property
    def boundary(self) -> dict:
        if self._stdio:
            return self._stdio.boundary
        return {"provider": "host", "transport": self.config.endpoint.transport}

    def stderr_tail(self) -> str:
        return safe_text(self._stdio.stderr_tail(), secrets=self._secrets) if self._stdio else ""

    def _is_transport_failure(self, error: BaseException) -> bool:
        """Distinguish JSON-RPC application errors from broken transports."""
        if not self.ready:
            return True
        import anyio
        from mcp import types
        from mcp.shared.exceptions import MCPError

        if isinstance(error, MCPError):
            err_data = getattr(error, "error", None)
            code = getattr(err_data, "code", None)
            return code == types.CONNECTION_CLOSED or (
                isinstance(self.config.endpoint, _URLEndpoint) and self.config.endpoint.transport == "streamable-http"
                and code == types.INVALID_REQUEST and err_data.message == "Session terminated"
            )
        return isinstance(
            error,
            (
                MCPConnectionError,
                EOFError,
                OSError,
                anyio.ClosedResourceError,
                anyio.BrokenResourceError,
                anyio.EndOfStream,
            ),
        )

    def call(self, tool: str, arguments: dict, signal) -> types.CallToolResult:
        return self._request(tool, signal, lambda session: session.call_tool(tool, arguments))

    def resource(self, operation, arguments, signal):
        from mcp.types import PaginatedRequestParams

        def request(session):
            if operation == "read_mcp_resource":
                return session.read_resource(arguments["uri"])
            cursor = arguments.get("cursor")
            params = PaginatedRequestParams(cursor=cursor) if cursor else None
            if operation == "list_mcp_resource_templates":
                return session.list_resource_templates(params=params)
            return session.list_resources(params=params)

        return self._request(operation, signal, request)

    def _request(self, tool, signal, request):
        import asyncio

        if signal is not None and signal.is_set():
            raise MCPCallCancelled(f"{self.name}: cancelled {tool}")
        with self._lock:
            if self._closed or self._done.is_set():
                unavailable = "connection closed"
            elif self.error is not None:
                unavailable = safe_text(self.error, secrets=self._secrets)
            else:
                unavailable = None
            if unavailable is not None:
                raise MCPConnectionError(
                    f"{self.name}: {unavailable}. Run /mcp reconnect to restart it.",
                    stderr=self.stderr_tail(), boundary=self.boundary,
                )
            if self.retired:
                raise MCPConnectionError(
                    f"{self.name}: connection replaced; retry with the refreshed tool set",
                    boundary=self.boundary,
                )
            self.inflight += 1
        transport_failed = False
        try:
            assert self._session is not None
            coroutine = request(self._session)
            try:
                future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
            except RuntimeError as error:
                coroutine.close()
                transport_failed = True
                with self._lock:
                    if not self._closed:
                        self.error = error
                        self.retired = True
                raise MCPConnectionError(
                    f"{self.name}: transport closed. Run /mcp reconnect to restart it.",
                    stderr=self.stderr_tail(),
                    boundary=self.boundary,
                ) from error
            deadline = time.monotonic() + self.config.call_timeout
            while True:
                if signal is not None and signal.is_set():
                    future.cancel()
                    raise MCPCallCancelled(f"{self.name}: cancelled {tool}")
                try:
                    return future.result(0.05)
                except FutureTimeout:
                    if self._done.is_set():
                        transport_failed = True
                        raise MCPConnectionError(f"{self.name}: connection closed. Run /mcp reconnect.") from None
                    if time.monotonic() >= deadline:
                        future.cancel()
                        transport_failed = True
                        error = TimeoutError(
                            f"{self.name}: tool call timed out after {self.config.call_timeout:g}s; "
                            "connection closed. Run /mcp reconnect to restart it."
                        )
                        with self._lock:
                            self.error = error
                            self.retired = True
                        raise error from None
                except Exception as error:
                    # Only transport failures poison & close the connection;
                    # normal JSON-RPC errors (e.g. -32602 Invalid Params) leave the server reusable.
                    if self._is_transport_failure(error):
                        transport_failed = True
                        with self._lock:
                            if not self._closed and self.error is None:
                                self.error = error
                            self.retired = True
                        raise MCPConnectionError(
                            f"{safe_text(self.error or error, secrets=self._secrets)}. Run /mcp reconnect."
                        ) from error
                    raise
        finally:
            with self._lock:
                self.inflight -= 1
                should_close = (self.retired or transport_failed) and self.inflight == 0
            if should_close:
                self.close()

    @cached_property
    def tool_catalog(self) -> list[tuple[types.Tool, str | None]]:
        """The handshake owns this list for the connection's entire lifetime."""
        catalog = []
        for spec in self.tools:
            if not spec.name or not self.config.allows(spec.name):
                continue
            schema = spec.input_schema
            supported = valid_schema(schema) and schema.get("type", "object") == "object"
            catalog.append((spec, tool_name(self.name, spec.name) if supported else None))
        return catalog

    def retire(self) -> None:
        with self._lock:
            self.retired = True
            should_close = self.inflight == 0
        if should_close:
            self.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cancel.set()
            thread = self._thread
        if thread is None or thread is threading.current_thread():
            return

        def stop():
            if self._ready.is_set():
                self._stop.set()
            else:
                self._owner.cancel()

        loop = self._loop
        if loop is not None and not self._done.is_set():
            try:
                loop.call_soon_threadsafe(stop)
            except RuntimeError:
                pass  # The loop already closed.
        thread.join(1)
        if thread.is_alive():
            # An unresponsive stateful peer can also hang the SDK's final DELETE.
            if self._loop is not None and self._owner is not None:
                try:
                    self._loop.call_soon_threadsafe(self._owner.cancel)
                except RuntimeError:
                    pass
            thread.join()
