"""Host-owned MCP pipes and HTTP connections. Import the SDK only when opening a transport."""

from __future__ import annotations

import io
import logging
import os
import shutil
import subprocess
import threading
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from virgo.diagnostics import safe_text
from virgo.execution import HostContext, ProcessRequest, cleanup_process

from .config import CALL_TIMEOUT, MCPConnectionError, _ServerConfig, _StdioEndpoint, _URLEndpoint

_STDERR_LIMIT = 8192
_MESSAGE_LIMIT = 8 * 1024 * 1024


def _resolve_host_argv(
    command: str,
    args: list[str],
    env: dict[str, str],
    *,
    platform_nt: bool = os.name == "nt",
    which=shutil.which,
) -> tuple[str, ...]:
    """Resolve Host command argv, supporting PATH lookup and .cmd/.bat on native Windows."""
    if not platform_nt:
        return (command, *args)
    path_value = next((v for k, v in env.items() if k.upper() == "PATH"), None)
    resolved = which(command, path=path_value) or command
    suffix = Path(resolved).suffix.lower()
    if suffix in {".cmd", ".bat"}:
        comspec = (
            next((v for k, v in env.items() if k.upper() == "COMSPEC"), None)
            or os.environ.get("COMSPEC")
            or "cmd.exe"
        )
        # 'call' prevents cmd.exe from stripping outer quotes when both the script path and args have spaces.
        return (comspec, "/d", "/c", "call", resolved, *args)
    return (resolved, *args)


def _host_base_env() -> dict[str, str]:
    """Host environment excluding exported shell functions."""
    return {key: value for key, value in os.environ.items() if not value.startswith("()")}


def _read_stdio_line(stream) -> bytes | None:
    """Read one bounded wire frame; EOF is distinct from an empty keepalive."""
    line = stream.readline(_MESSAGE_LIMIT + 1)
    if not line:
        return None
    if line.endswith(b"\n"):
        return line[:-1].rstrip(b"\r")
    if len(line) > _MESSAGE_LIMIT:
        raise MCPConnectionError("MCP response exceeded the message limit")
    raise MCPConnectionError("MCP server closed with an incomplete message")


class _StdioTransport:
    """Own the Host child and all three process pipes for one stdio connection."""

    def __init__(self, endpoint: _StdioEndpoint, context: HostContext):
        self.endpoint = endpoint
        self.context = context
        self._process = None
        self._process_cleaned = False
        self._stderr_buffer = bytearray()
        self._stderr_lock = threading.Lock()

    @property
    def running(self):
        return self._process is not None and self._process.poll() is None

    @property
    def boundary(self):
        return getattr(self._process, "_virgo_boundary", None) or {
            **self.context.describe(),
            "payload_started": self._process is not None,
            "side_effects": "possible" if self._process is not None else "none",
            "cleanup": "executor_completed" if self._process_cleaned else "pending",
        }

    def stderr_tail(self):
        with self._stderr_lock:
            return bytes(self._stderr_buffer).decode("utf-8", errors="replace")

    @asynccontextmanager
    async def open(self, name, cancel, disconnected):
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, "wb", buffering=0) as stderr:
            reader = threading.Thread(target=self._drain_stderr, args=(read_fd,), daemon=True, name=f"mcp-{name}-stderr")
            reader.start()
            try:
                request = self._request(stderr)
                self._process = self.context.run_process(request, cancel)
                async with self._streams(disconnected) as streams:
                    yield streams
            finally:
                self._terminate()
                stderr.close()
                reader.join()

    def _drain_stderr(self, fd: int) -> None:
        """Keep only a bounded tail; a noisy server must not grow memory forever."""
        try:
            with os.fdopen(fd, "rb", buffering=0) as stream:
                while chunk := stream.read(4096):
                    with self._stderr_lock:
                        self._stderr_buffer.extend(chunk)
                        if len(self._stderr_buffer) > _STDERR_LIMIT:
                            del self._stderr_buffer[:-_STDERR_LIMIT]
        except (OSError, ValueError):
            pass

    def _request(self, stderr) -> ProcessRequest:
        base_env = _host_base_env()
        merged_for_lookup = {**base_env, **self.endpoint.env}
        argv = _resolve_host_argv(self.endpoint.command, self.endpoint.args, merged_for_lookup)
        return ProcessRequest(
            argv=argv,
            cwd=self.context.workspace,
            env=base_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env_overrides=self.endpoint.env,
        )

    def _terminate(self) -> None:
        process = self._process
        if process is None or self._process_cleaned:
            return
        self._process_cleaned = True
        try:
            cleanup_process(process)
        finally:
            for stream in (
                getattr(process, "stdin", None),
                getattr(process, "stdout", None),
                getattr(process, "stderr", None),
            ):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass

    @asynccontextmanager
    async def _streams(self, disconnected):
        """Bounded newline JSON-RPC framing bridged over SandboxExecutor pipes."""
        import asyncio

        import anyio
        from mcp.shared.message import SessionMessage
        from mcp.types import jsonrpc_message_adapter

        received, read = anyio.create_memory_object_stream(0)
        write, outgoing = anyio.create_memory_object_stream(0)
        process = self._process
        assert process is not None and process.stdin is not None and process.stdout is not None

        # WindowsProcess exposes an unbuffered pipe, Popen an already-buffered one.
        stdout = process.stdout
        if isinstance(stdout, io.RawIOBase):
            stdout = io.BufferedReader(stdout)

        async def receive():
            try:
                async with received:
                    while (line := await asyncio.to_thread(_read_stdio_line, stdout)) is not None:
                        if line:
                            await received.send(SessionMessage(jsonrpc_message_adapter.validate_json(line)))
            except Exception as error:
                disconnected(error)
            else:
                disconnected(MCPConnectionError("MCP server closed its transport"))

        def send_bytes(data: bytes) -> None:
            view = memoryview(data)
            while view:
                written = process.stdin.write(view)
                if not written:
                    raise MCPConnectionError("MCP stdin closed during dispatch; effects are unknown")
                view = view[written:]
            process.stdin.flush()

        async def send():
            try:
                async with outgoing:
                    async for item in outgoing:
                        data = (item.message.model_dump_json(by_alias=True, exclude_unset=True) + "\n").encode("utf-8")
                        if len(data) > _MESSAGE_LIMIT:
                            raise MCPConnectionError("MCP request exceeded the message limit")
                        await asyncio.to_thread(send_bytes, data)
            except Exception as error:
                disconnected(error)
                await received.aclose()

        tasks = [asyncio.create_task(receive()), asyncio.create_task(send())]
        try:
            yield {"read_stream": read, "write_stream": write}
        finally:
            try:
                await asyncio.to_thread(self._terminate)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                for stream in (read, write, received, outgoing):
                    await stream.aclose()


# The SDK and httpx2 log URLs and exception tracebacks before control returns
# to Virgo. Each connection owns its loop thread, so concurrent servers use
# their own credentials even for SDK background tasks.
_http_log_context = threading.local()


def _redact_http_log(record: logging.LogRecord) -> bool:
    secrets = getattr(_http_log_context, "secrets", None)
    if secrets is not None:
        record.msg = safe_text(record.getMessage(), secrets=secrets)
        record.args = ()
        if record.exc_info:
            record.exc_text = safe_text(logging.Formatter().formatException(record.exc_info), secrets=secrets)
            record.exc_info = None
    return True


@asynccontextmanager
async def _url_transport(config: _ServerConfig, secrets: tuple[str, ...], disconnected):
    import httpx2
    from mcp.client.sse import sse_client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher

    endpoint = config.endpoint
    assert isinstance(endpoint, _URLEndpoint)
    read_timeout = max(config.call_timeout, CALL_TIMEOUT)

    _http_log_context.secrets = secrets
    for name in ("httpx2", "mcp.client.sse", "mcp.client.streamable_http", "mcp.shared.jsonrpc_dispatcher", "client"):
        logging.getLogger(name).addFilter(_redact_http_log)

    # Legacy SSE's SDK writer logs POST failures without resolving the request.
    # Observe dispatch failures before the writer consumes them.
    class HTTPClient(httpx2.AsyncClient):
        async def send(self, request, **kwargs):
            try:
                response = await super().send(request, **kwargs)
            except httpx2.RequestError as error:
                if request.method == "POST":
                    disconnected(error)
                raise
            if request.method == "POST" and (
                response.is_redirect or (endpoint.transport == "sse" and not response.is_success)
            ):
                disconnected(MCPConnectionError(f"MCP POST returned HTTP {response.status_code}"))
            return response

    def client_factory(**kwargs):
        return HTTPClient(max_redirects=0, **kwargs)

    class Dispatcher(JSONRPCDispatcher):
        async def run(self, *args, **kwargs):
            # The SDK resolves pending calls on EOF. Also retire an idle connection.
            await super().run(*args, **kwargs)
            disconnected(MCPConnectionError("MCP server closed its transport"))

    async with AsyncExitStack() as stack:
        if endpoint.transport == "sse":
            transport = sse_client(
                endpoint.url, headers=endpoint.headers, timeout=config.timeout,
                sse_read_timeout=read_timeout, httpx_client_factory=client_factory,
            )
        else:
            timeout = httpx2.Timeout(config.timeout, read=read_timeout)
            client = await stack.enter_async_context(client_factory(headers=endpoint.headers, timeout=timeout))
            transport = streamable_http_client(endpoint.url, http_client=client)
        read, write = await stack.enter_async_context(transport)
        yield {"dispatcher": Dispatcher(read, write)}
