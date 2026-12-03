"""Built-in MCP extension: connect configured stdio and HTTP servers and expose their tools.

Loaded automatically as a built-in extension. Disable with
``extensions.mcp.enabled=false`` or ``--no-extensions``, or override with
``~/.virgo/extensions/mcp.py`` (or a trusted ``.virgo/extensions/mcp.py``).

Servers are configured in ``~/.virgo/mcp.json`` (or ``.virgo/mcp.json`` in a
trusted project), or under the ``mcpServers`` setting, using the common format::

    {"mcpServers": {"github": {"command": "npx",
                               "args": ["-y", "@modelcontextprotocol/server-github"],
                               "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"}}}}

The official MCP Python SDK is imported lazily only when at least one server is
configured, so sessions without MCP servers incur zero SDK import overhead.

The Host integration launches stdio servers via SandboxExecutor and connects
to configured HTTP endpoints. Main and subagent runtimes share each connection.
Mutating MCP tools remain subject to permission approvals bound to the server's config
fingerprint. Tools become ``mcp__<server>__<tool>``. ``/mcp`` shows connection
state and ``/mcp reconnect`` reloads the configuration; ``mcp_status`` is
exposed dynamically whenever servers are configured.
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING

from virgo import diagnostics
from virgo.agent import AgentTool, ToolResult
from virgo.ai.types import ImageContent, TextContent
from virgo.diagnostics import capture_error, safe_text
from virgo.file_access import same_directory
from virgo.tools.images import IMAGE_TYPES, MAX_IMAGE_BYTES
from virgo.tools.output import add_output_records, budget_result_text, save_output
from virgo.tools.output_json import json_items_result

from .config import CALL_TIMEOUT as CALL_TIMEOUT
from .config import MCPCallCancelled, MCPConnectionError, _json_object, _norm, _secrets, tool_name
from .config import _validate_config as _validate_config
from .connection import MAX_TOOL_PAGES as MAX_TOOL_PAGES
from .connection import _Connection
from .transport import _resolve_host_argv as _resolve_host_argv

if TYPE_CHECKING:
    from mcp import types


STARTUP_WAIT = 2.0


class _Attachments:
    """Keep image indices, saved IDs and partial storage failures local to one reply."""

    def __init__(self, cwd, name, execution_context):
        self.cwd = cwd
        self.name = name
        self.execution_context = execution_context
        self.images = []
        self.records = []
        self.failure = None

    def add(self, blob, mime):
        metadata = {"base64_chars": len(blob)}
        media_type = (mime or "").partition(";")[0].strip().lower()
        # Padding distinguishes decoded lengths that share the same base64 length.
        decoded_size = len(blob) * 3 // 4 - blob.endswith("=") - blob.endswith("==")
        if media_type in IMAGE_TYPES.values() and decoded_size <= MAX_IMAGE_BYTES:
            metadata["image_index"] = len(self.images)
            self.images.append(ImageContent(blob, media_type))
            return metadata
        if self.execution_context is None:
            message = "The tool already ran. Saving this attachment requires its originating runtime."
            self.failure = self.failure or ValueError(message)
            return {**metadata, "error": message}
        try:
            record = save_output(blob, self.cwd, self.name, execution_context=self.execution_context)
        except OSError as error:
            self.failure = self.failure or error
            return {**metadata, "error": "The tool already ran, but this attachment could not be stored."}
        self.records.append(record)
        metadata.update(encoding="base64", output_id=record.id)
        return metadata

    def finish(self, result, secrets):
        result.details = add_output_records(result.details, self.records)
        if self.failure is not None:
            result.is_error = True
            if "error" not in result.details:
                result.details["error"] = capture_error(self.failure, phase="tool.execute", secrets=secrets)
        return result


def _content(result: types.CallToolResult, cwd: Path, name: str, *, execution_context, secrets, details) -> ToolResult:
    converted = ToolResult([], details=details, is_error=bool(result.is_error))
    sensitive = diagnostics._secrets(secrets) if result.is_error else ()

    def add_text(text: str) -> None:
        if result.is_error:
            # Redact the full block before budgeting so read_output is safe and complete.
            try:
                text = diagnostics._redact(text, sensitive)
            except Exception:
                text = "[text unavailable: diagnostic redaction failed]"
        converted.content.append(TextContent(text))

    attachments = _Attachments(cwd, name, execution_context)
    for item in result.content:
        if item.type == "text":
            add_text(item.text)
        elif item.type == "image":
            metadata = attachments.add(item.data, item.mime_type)
            if "image_index" in metadata:
                converted.content.append(attachments.images[-1])
            else:
                add_text(json.dumps({"mime_type": item.mime_type, **metadata}, ensure_ascii=False))
        elif item.type == "audio":
            add_text(f"[audio {item.mime_type}]")
        elif item.type == "resource":
            resource = item.resource
            metadata = {"uri": str(resource.uri), "mime_type": resource.mime_type}
            if getattr(resource, "blob", None) is not None:
                metadata.update(attachments.add(resource.blob, resource.mime_type))
                if "image_index" in metadata:
                    converted.content.append(attachments.images[-1])
            add_text(json.dumps(metadata, ensure_ascii=False) + "\n" + (getattr(resource, "text", "") or ""))
        elif item.type == "resource_link":
            add_text(json.dumps(item.model_dump(mode="json", by_alias=True, exclude_none=True), ensure_ascii=False))
        else:
            payload = item.model_dump(mode="json", by_alias=True, exclude_none=True)
            add_text(json.dumps(payload, ensure_ascii=False))
    fields = getattr(result, "structured_content", None)
    if fields is not None:
        structured = json.dumps(fields, ensure_ascii=False, sort_keys=True)
        # MCP servers may also provide the same JSON as a compatibility text block.
        for item in result.content:
            if item.type != "text" or not item.text.lstrip().startswith("{"):
                continue
            if item.text == structured:
                break
            try:
                if json.dumps(json.loads(item.text), ensure_ascii=False, sort_keys=True) == structured:
                    break
            except (ValueError, RecursionError):
                continue
        else:
            add_text(structured)
    if not converted.content:
        add_text("(no content)")
    attachments.finish(converted, secrets)
    if failure := budget_result_text(converted, cwd, name, execution_context, remember=True):
        converted.details["error"] = capture_error(failure, phase="tool.execute", secrets=secrets)
    return converted


def _call_details(connection, name):
    return {"mcp": True, "server": connection.name, "tool": name, "boundary": connection.boundary}


def _call_error(connection, name, ctx, error):
    details = _call_details(connection, name)
    message = safe_text(error, secrets=connection._secrets)
    if isinstance(error, MCPCallCancelled):
        details.update(status="aborted", cancelled=True)
        return ToolResult.error(message, details=details)
    message = f"{connection.name}: {message}"
    stderr = connection.stderr_tail() if not connection.ready else ""
    if stderr:
        details["stderr"] = stderr
        if stderr not in message:
            message += f"\n{stderr}"
    details["error"] = capture_error(
        error, phase="tool.execute", secrets=connection._secrets, message=message,
        context={"agent": ctx.agent, "tool_name": name, "tool_call_id": ctx.call_id, "server": connection.name},
    )
    return ToolResult.error(message, details=details)


def _agent_tool(api, connection: _Connection, spec, name: str) -> AgentTool:
    raw_name = spec.name

    def execute(args, ctx):
        try:
            result = connection.call(raw_name, args, ctx.signal)
            runtime = api.runtime_for_context(ctx)
            return _content(
                result, ctx.cwd, name,
                execution_context=runtime.execution_context if runtime is not None else None,
                secrets=connection._secrets, details=_call_details(connection, name),
            )
        except Exception as error:
            return _call_error(connection, name, ctx, error)

    description = (spec.description or "").strip() or (
        f"Call {raw_name} with the schema declared by this server. No usage description was supplied."
    )
    annotations = getattr(spec, "annotations", None)
    read_only = getattr(annotations, "read_only_hint", None) is True
    if annotations is not None:
        hints = annotations.model_dump(by_alias=True, exclude_none=True, include={
            "destructive_hint", "idempotent_hint", "open_world_hint",
        })
        if hints:
            description += " Server-declared hints: " + json.dumps(hints)
    return AgentTool(
        name, f"[MCP {connection.name}] {description}",
        deepcopy(spec.input_schema or {"type": "object", "properties": {}}), execute,
        side_effect="read" if read_only else "write", config_fingerprint=connection.fingerprint,
        batch_group=lambda args: connection.name,
    )


def _resource_tools(api, connections):
    servers = {connection.name: connection for connection in connections if connection.supports_resources}
    if not servers:
        return []

    def build(name, description, field):
        def execute(args, ctx):
            connection = servers.get(args["server"])
            runtime = api.runtime_for_context(ctx)
            if connection is None or runtime is None:
                return ToolResult.error("MCP resource server or calling runtime unavailable.")
            try:
                started = time.monotonic()
                result = connection.resource(name, args, ctx.signal)
                details = _call_details(connection, name)
                if name == "read_mcp_resource":
                    attachments = _Attachments(ctx.cwd, name, runtime.execution_context)
                    data = result.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for item in data["contents"]:
                        if "blob" in item:
                            blob = item.pop("blob")
                            item.update(attachments.add(blob, item.get("mimeType")))
                    converted = json_items_result(data, "contents", ctx.cwd, name, runtime.execution_context,
                                                  details=details, images=attachments.images, secrets=connection._secrets,
                                                  duration=time.monotonic() - started)
                    return attachments.finish(converted, connection._secrets)
                payload = result.model_dump_json(by_alias=True, exclude_none=True)
                converted = ToolResult.text(payload, details=details)
                if failure := budget_result_text(converted, ctx.cwd, name, runtime.execution_context, remember=True):
                    details["error"] = capture_error(failure, phase="tool.execute", secrets=connection._secrets)
                return converted
            except Exception as error:
                return _call_error(connection, name, ctx, error)

        field_usage = ("Exact resource URI obtained from this server's resource list or template."
                       if field == "uri" else "Opaque nextCursor from this server's previous page. Omit to start.")
        schema = {
            "type": "object",
            "properties": {
                "server": {"type": "string", "enum": sorted(servers), "description": "Configured MCP server name."},
                field: {"type": "string", "minLength": 1, "description": field_usage},
            },
            "required": ["server", "uri"] if field == "uri" else ["server"],
            "additionalProperties": False,
        }
        return AgentTool(name, description, schema, execute, side_effect="read", execution_scope="broker",
                         batch_group=lambda args: args["server"])

    return [build("list_mcp_resources", "Return resources with URI and metadata, plus nextCursor when another page exists.", "cursor"),
            build("list_mcp_resource_templates", "Return resourceTemplates with uriTemplate and metadata, plus nextCursor when another page exists.", "cursor"),
            build("read_mcp_resource", "Read a resource. JSON contents contain text, zero-based image_index into returned images, or output_id with encoding=base64 for binary data.", "uri")]


class _Manager:
    def __init__(self, api):
        self.api = api
        self._lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self.discovery = None
        if api.settings.get("extensions.mcp.deferTools") is True:
            from .discovery import ToolDiscovery

            self.discovery = ToolDiscovery(api)
        self.connections: dict[str, _Connection] = {}
        self.failures: dict[str, str] = {}
        self.configured: list[str] = []
        self.retired: list[_Connection] = []
        self._reconnecting: set[_Connection] = set()
        self._connecting: set[str] = set()
        self._published_counts: dict[str, int] = {}
        self._warned_collisions: set[tuple[str, str, str]] = set()
        self._warned_generation = -1
        self._generation = 0
        self._closed = False
        self._startup_cancel: threading.Event | None = None
        self._startup_thread: threading.Thread | None = None
        self._status_published = False
        self._status_tool = AgentTool(
            "mcp_status",
            "Inspect cached connection state and tool counts for configured MCP servers.",
            {
                "type": "object",
                "properties": {
                    "server": {"type": "string", "description": "Exact configured server name. Omit for all servers."},
                },
                "additionalProperties": False,
            },
            self.status_tool,
            side_effect="read",
            execution_scope="broker",
        )

    def _read_servers_file(self, path: Path) -> dict:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_json_object)
            if not isinstance(data, dict):
                raise ValueError("configuration must be a JSON object")
            listed = data.get("mcpServers", {})
            if listed is None:
                return {}
            if not isinstance(listed, dict):
                raise ValueError("mcpServers must be an object")
            return listed
        except (OSError, ValueError) as error:
            self.api.ui.print(f"[mcp: invalid {path}: {safe_text(error)}]", "error")
            return {}

    def load_config(self) -> dict:
        servers: dict = {}

        def read_directory(path: Path) -> None:
            for filename in ("mcp.json", "settings.json"):
                servers.update(self._read_servers_file(path / filename))

        paths = self.api.paths
        read_directory(paths.user)
        if not same_directory(paths.project, paths.user):
            if self.api.project_trusted:
                read_directory(paths.project)
            elif (paths.project / "mcp.json").is_file():
                self.api.ui.print(
                    "[mcp: ignored untrusted project .virgo/mcp.json; add this directory to "
                    "extensions.trustedProjects or pass --trust-project-extensions]",
                    "warn",
                )
        overrides = getattr(self.api.settings, "overrides", None)
        from_overrides = overrides.get("mcpServers") if isinstance(overrides, dict) else None
        if isinstance(from_overrides, dict):
            servers.update(from_overrides)
        elif from_overrides is not None:
            self.api.ui.print("[mcp: invalid settings: mcpServers must be an object]", "error")
        valid: dict = {}
        for name, config in servers.items():
            if not isinstance(config, dict):
                self.api.ui.print(f"[mcp: invalid server {name!r}: expected an object]", "error")
                continue
            if config.get("disabled"):
                continue
            valid[name] = config
        return valid

    def _report_failure(self, name: str, error: Exception, secrets: tuple[str, ...]) -> str:
        if not isinstance(error, MCPCallCancelled):
            context = {"server": name}
            if isinstance(error, MCPConnectionError):
                if error.stderr:
                    context["stderr"] = error.stderr
                if error.boundary is not None:
                    context["boundary"] = error.boundary
            record = capture_error(error, phase="mcp.connect", context=context, secrets=secrets)
            self.api.report_error(record, phase="mcp.connect", notify=False)
        return safe_text(error, secrets=secrets)

    def _prepare(self, config: dict, signal) -> tuple[list[_Connection], dict[str, str]]:
        pending = []
        failures = {}
        for name, fields in config.items():
            try:
                pending.append(_Connection(name, fields, self.api.host_context(), signal=signal))
            except Exception as error:
                failures[name] = self._report_failure(name, error, _secrets(fields))
        return pending, failures

    def _connect_one(self, connection: _Connection) -> tuple[str, _Connection | None, str | None]:
        try:
            connection.connect()
            return connection.name, connection, None
        except Exception as error:
            return connection.name, None, self._report_failure(connection.name, error, connection._secrets)

    def _connect_all(self, pending: list[_Connection]):
        if pending:
            with ThreadPoolExecutor(max_workers=min(8, len(pending))) as pool:
                futures = [pool.submit(self._connect_one, conn) for conn in pending]
                for future in as_completed(futures):
                    yield future.result()

    def _warn_collision(self, key, message: str) -> None:
        if key not in self._warned_collisions:
            self._warned_collisions.add(key)
            self.api.ui.print(message, "warn")

    def _publish(self) -> None:
        with self._publish_lock:
            with self._lock:
                if self._closed:
                    return
                generation = self._generation
                ordered_names = dict.fromkeys([*self.configured, *sorted(self.connections)])
                snapshot = [self.connections[name] for name in ordered_names if name in self.connections]
            if generation != self._warned_generation:
                self._warned_collisions.clear()
                self._warned_generation = generation
            # Pre-detect normalized server collisions from all configured servers so
            # handshake completion order or incremental startup never rebinds a name.
            server_norm_counts = Counter(map(_norm, ordered_names))
            candidates = []
            for connection in snapshot:
                for spec, base in connection.tool_catalog:
                    if base is None:
                        self.api.ui.print(
                            f"[mcp: {connection.name}/{spec.name} has an unsupported input schema; skipped]",
                            "warn",
                        )
                    else:
                        candidates.append((connection, spec, base))

            base_counts = Counter(base for _, _, base in candidates)
            entries = []
            published_servers: dict[str, str] = {}
            counts = dict.fromkeys((conn.name for conn in snapshot), 0)
            for connection, spec, base in candidates:
                server = connection.name
                name = base
                if server_norm_counts[_norm(server)] > 1 or base_counts[base] > 1:
                    name = tool_name(server, spec.name, disambiguate=True)
                    if name != base:
                        self._warn_collision(
                            (server, spec.name, name),
                            f"[mcp: renamed colliding tool {server}/{spec.name} from {base!r} to {name!r}]",
                        )
                if name in published_servers:
                    self._warn_collision(
                        (server, spec.name, f"skip:{name}"),
                        f"[mcp: skipped duplicate tool {server}/{spec.name} ({name!r})]",
                    )
                    continue
                published_servers[name] = server
                counts[server] += 1
                entries.append((_agent_tool(self.api, connection, spec, name), ("main", "subagent")))
            with self._lock:
                if self._closed:
                    return
                self._published_counts = counts
            if self.discovery is not None:
                self.discovery.publish(entries, published_servers)
            self.api.replace_tools("mcp", entries)
            self.api.replace_tools("mcp_resources", [
                (tool, ("main", "subagent")) for tool in _resource_tools(self.api, snapshot)
            ])
            self._sync_status_tool_locked()

    def _sync_status_tool_locked(self) -> None:
        with self._lock:
            if self._closed:
                return
            should_publish = bool(self.configured or self.connections or self.failures)
        if should_publish == self._status_published:
            return
        entries = [(self._status_tool, ("main", "subagent"))] if should_publish else []
        self.api.replace_tools("mcp_status", entries)
        self._status_published = should_publish

    def _sync_status_tool(self) -> None:
        with self._publish_lock:
            self._sync_status_tool_locked()

    def _cancel_startup(self) -> None:
        with self._lock:
            cancel = self._startup_cancel
            thread = self._startup_thread
        if cancel is not None:
            cancel.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(5)

    def start(self, *, signal=None, wait: float | None = STARTUP_WAIT) -> None:
        config = self.load_config()
        cancel = threading.Event()
        pending, failures = self._prepare(config, cancel)
        done = threading.Event()
        with self._lock:
            self._generation += 1
            generation = self._generation
            self.configured = list(config)
            self.connections = {}
            self.failures = failures
            self._connecting = {conn.name for conn in pending}
            self._published_counts = {}
            self._startup_cancel = cancel

        def worker() -> None:
            try:
                for name, connection, failure in self._connect_all(pending):
                    stale = False
                    with self._lock:
                        if self._closed or self._generation != generation:
                            stale = True
                        else:
                            self._connecting.discard(name)
                            if connection is not None:
                                self.connections[name] = connection
                            else:
                                self.failures[name] = failure or "connection failed"
                    if stale:
                        if connection is not None:
                            connection.close()
                    else:
                        self._publish()
            finally:
                with self._lock:
                    if self._generation == generation:
                        self._connecting.clear()
                done.set()

        if not pending:
            done.set()
            self._publish()
            return
        thread = threading.Thread(target=worker, daemon=True, name="mcp-startup")
        with self._lock:
            self._startup_thread = thread
        self._publish()
        thread.start()
        if wait == 0:
            return
        deadline = None if wait is None else time.monotonic() + wait
        while not done.wait(0.05):
            if signal is not None and signal.is_set():
                cancel.set()
                break
            if deadline is not None and time.monotonic() >= deadline:
                break

    def reconnect(self, *, signal=None) -> bool:
        # Never hold self._lock across _connect_all(), retire(), or close().
        self._cancel_startup()
        config = self.load_config()
        pending, failures = self._prepare(config, signal)
        with self._lock:
            if self._closed:
                return False
            self._reconnecting.update(pending)
        candidates = {}
        try:
            if not failures:
                for name, connection, failure in self._connect_all(pending):
                    if connection is None:
                        failures[name] = failure or "connection failed"
                    else:
                        candidates[name] = connection
            with self._lock:
                if self._closed:
                    return False  # close() took ownership of the pending connections.
                self.configured = list(config)
                self.failures = failures
                if not failures:
                    self._generation += 1
                    previous = list(self.connections.values())
                    self.connections = candidates
                    self._connecting.clear()
                    self.retired = [conn for conn in self.retired if not conn.closed] + previous
            if failures:
                for connection in candidates.values():
                    connection.close()
                self._sync_status_tool()
                return False
        finally:
            with self._lock:
                self._reconnecting.difference_update(pending)
        self._publish()
        for connection in previous:
            connection.retire()
        return True

    def status(self) -> list[dict]:
        with self._lock:
            names = list(dict.fromkeys([*self.configured, *self.connections, *self.failures]))
            connections = dict(self.connections)
            failures = dict(self.failures)
            connecting = set(self._connecting)
            published_counts = dict(self._published_counts)
        rows = []
        for name in names:
            connection = connections.get(name)
            row = {"server": name, "state": "connecting", "tools": 0, "error": None}
            if connection is not None and connection.ready:
                row.update(
                    state="ready", tools=published_counts.get(name, len(connection.tools)),
                    boundary=connection.boundary,
                )
                if skipped := [spec.name for spec, base in connection.tool_catalog if base is None]:
                    row["skipped_tools"] = skipped
            elif name not in connecting:
                error = failures.get(name)
                if error is None and connection is not None and connection.error is not None:
                    error = safe_text(connection.error, secrets=connection._secrets)
                row.update(state="unavailable", error=error or "not connected")
                if connection is not None:
                    row["boundary"] = connection.boundary
                    if stderr := connection.stderr_tail():
                        row["stderr"] = stderr
            rows.append(row)
        return rows

    def status_tool(self, args: dict, ctx) -> ToolResult:
        # Works safely even when ctx.origin is None.
        rows = self.status()
        server = args.get("server")
        if server:
            known = ", ".join(row["server"] for row in rows)
            rows = [row for row in rows if row["server"] == server]
            if not rows:
                return ToolResult.error(f"No configured MCP server named {server!r}. Configured servers: {known}.")
        return ToolResult.text(
            json.dumps({"servers": rows}, ensure_ascii=False), details={"mcp_status": rows}
        )

    def command(self, _session, args: str) -> None:
        if args.strip() == "reconnect":
            if self.reconnect():
                self.api.ui.print("MCP servers reconnected.")
            else:
                self.api.ui.print("MCP reconnection failed; previous connections retained.", "error")
                with self._lock:
                    failures = dict(self.failures)
                for name, error in failures.items():
                    self.api.ui.print(f"  {name}: error: {error}", "error")
        rows = self.status()
        if not rows:
            self.api.ui.print("No MCP servers configured (~/.virgo/mcp.json or trusted .virgo/mcp.json).")
            return
        for row in rows:
            if row["state"] == "connecting":
                state = "connecting..."
            elif row["error"]:
                state = f"error: {row['error']}"
            else:
                state = f"{row['tools']} tools"
            self.api.ui.print(f"  {row['server']}: {state}")

    def close(self) -> None:
        # Snapshot and clear under lock, then close outside lock.
        with self._lock:
            self._closed = True
            self._generation += 1
            cancel = self._startup_cancel
            thread = self._startup_thread
            to_close = {*self.connections.values(), *self.retired, *self._reconnecting}
            self._reconnecting.clear()
            self.connections.clear()
            self.retired.clear()
            self._connecting.clear()
        if cancel is not None:
            cancel.set()
        for connection in to_close:
            connection.close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(5)


def setup(api) -> None:
    manager = _Manager(api)
    api.on_cleanup(manager.close)
    manager.start()
    api.register_command(
        "mcp",
        manager.command,
        "show MCP servers (/mcp reconnect)",
        argument_hint="[reconnect]",
    )
