#!/usr/bin/env python3
"""Shared primitives for the autonomous Java index collector/comparator."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import threading
from typing import Any, Iterator
from urllib import request as urllib_request
from urllib.error import HTTPError, URLError


SCHEMA_VERSION = 1
MCP_RESPONSE_MAX_BYTES = 64 * 1024 * 1024


class ToolError(RuntimeError):
    pass


class McpRequestTimeout(ToolError):
    kind = 'timeout'
    response = {}


class McpRemoteError(ToolError):
    """Redacted public message; remote diagnostics belong only in artifacts."""
    def __init__(self, message: str, kind: str, response: Any):
        super().__init__(message)
        self.kind, self.response = kind, response

    def index_not_ready(self) -> bool:
        if self.kind != 'tool' or not isinstance(self.response, dict) or self.response.get('isError') is not True:
            return False
        content = self.response.get('content')
        return isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) \
            and content[0].get('type') == 'text' and isinstance(content[0].get('text'), str) \
            and content[0]['text'].startswith('IDE index is not ready (dumb mode)')


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_id(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def oracle_response_id(tool: str, request_json: str, response_json: str) -> str:
    digest = hashlib.sha256()
    for value in (tool, request_json, response_json):
        digest.update(value.encode())
        digest.update(b"\0")
    return digest.hexdigest()


def is_archive_member_path(value: str) -> bool:
    archive, separator, entry = value.rpartition('!/')
    return bool(separator and entry and archive.lower().endswith(('.jar', '.zip')))


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def adapter_digest() -> str:
    """Invalidate checkpoints when execution or normalization code changes."""
    directory = Path(__file__).resolve().parent
    sources = {}
    # This is one flat directory of comparator code, never target source or
    # artifact traversal. A new helper cannot fall out of a handwritten list.
    for path in directory.iterdir():
        if path.suffix not in {'.py', '.java'} or path.name.startswith('test_'):
            continue
        if path.is_symlink():
            raise ToolError('comparison runtime source link has unresolved fingerprint scope')
        if path.is_file():
            sources[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    # Several acceptance matrices derive their cases from the CLI and
    # indexer declarations. Their inputs can change while the binary is fixed.
    for name in ('Cargo.toml', 'src/main.rs', 'src/indexer.rs'):
        path = directory.parents[1] / name
        if path.is_symlink():
            raise ToolError('comparison specification source link has unresolved fingerprint scope')
        sources[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    return stable_id(sources)


def verify_adapter_snapshot(state, initial, current):
    if initial == current:
        return
    with state:
        state.execute("INSERT OR REPLACE INTO metadata VALUES ('fixture_invalidated','1')")
    raise ToolError('comparison adapter changed during execution. Evidence is invalid')


def reject_invalid_adapter_snapshot(metadata):
    if metadata.get('fixture_invalidated') == '1':
        raise ToolError('comparison evidence was invalidated by an adapter change')


def connect(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.create_function("oracle_response_id", 3, oracle_response_id, deterministic=True)
    connection.execute("PRAGMA foreign_keys = ON")
    if not read_only:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
    return connection


def java_files(project_root: Path) -> Iterator[Path]:
    ignored = {".arc", ".git", ".gradle", ".idea", "build", "target"}

    def fail(error):
        # Missing directories are not evidence that their declarations are
        # absent. Let the caller keep the traversal explicitly incomplete.
        raise error

    boundary = project_root.resolve()
    for directory, names, files in os.walk(project_root, followlinks=False, onerror=fail):
        names[:] = sorted(name for name in names if name not in ignored)
        for name in sorted(files):
            if name.endswith(".java"):
                path = Path(directory, name)
                if path.is_symlink():
                    try:
                        resolved = path.resolve()
                    except (OSError, RuntimeError) as error:
                        raise ToolError('Java source link cannot be resolved within target') from error
                    if not resolved.is_relative_to(boundary):
                        raise ToolError('Java source link points outside target; source scope unresolved')
                yield path


def source_snapshot(project_root: Path) -> tuple[str, list[dict[str, Any]]]:
    digest = hashlib.sha256()
    entries: list[dict[str, Any]] = []
    for path in java_files(project_root):
        relative = path.relative_to(project_root).as_posix()
        file_digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                file_digest.update(chunk)
        item = {"path": relative, "size": path.stat().st_size, "sha256": file_digest.hexdigest()}
        entries.append(item)
        digest.update(canonical_json(item).encode())
        digest.update(b"\n")
    return digest.hexdigest(), entries


def java_code_without_literals(text: str) -> str:
    result: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        if text.startswith("//", index):
            newline = text.find("\n", index + 2)
            if newline < 0:
                break
            result.append("\n")
            index = newline + 1
        elif text.startswith("/*", index):
            result.append(" ")
            end = text.find("*/", index + 2)
            if end < 0:
                result.extend("\n" for character in text[index:] if character == "\n")
                break
            result.extend("\n" for character in text[index:end + 2] if character == "\n")
            index = end + 2
        elif text.startswith('\"\"\"', index):
            end = text.find('\"\"\"', index + 3)
            if end < 0:
                result.extend("\n" for character in text[index:] if character == "\n")
                break
            result.extend("\n" for character in text[index:end + 3] if character == "\n")
            index = end + 3
        elif text[index] in {'\"', "'"}:
            quote = text[index]
            index += 1
            while index < length:
                if text[index] == "\\":
                    index += 2
                elif text[index] == quote:
                    index += 1
                    break
                else:
                    if text[index] == "\n":
                        result.append("\n")
                    index += 1
        else:
            result.append(text[index])
            index += 1
    return "".join(result)


def java_identifier_candidates(project_root: Path) -> set[str]:
    # This is deliberately an over-approximation. Candidates only partition
    # MCP queries; they never become oracle declarations. Comments and string
    # literals are skipped because their prose otherwise dominates the trie.
    pattern = re.compile(r"(?<![\w$])([_$\w]+)", re.UNICODE)
    result: set[str] = set()
    for path in java_files(project_root):
        text = java_code_without_literals(path.read_text(encoding="utf-8", errors="replace"))
        for match in pattern.finditer(text):
            value = match.group(1)
            if value and (value[0] in "_$" or value[0].isalpha()):
                result.add(value)
    return result


def discover_mcp_url(server_name: str, codex_binary: str = "codex") -> str:
    completed = subprocess.run(
        [codex_binary, "mcp", "get", server_name, "--json"],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise ToolError(f"codex mcp get failed: {completed.stderr.strip()}")
    try:
        config = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise ToolError("codex mcp get did not return JSON") from error
    transport = config.get("transport", {})
    if transport.get("type") != "streamable_http" or not transport.get("url"):
        raise ToolError(f"MCP {server_name!r} is not a streamable_http server")
    if not config.get("enabled", False):
        raise ToolError(f"MCP {server_name!r} is disabled")
    return str(transport["url"])


class StreamableHttpMcpClient:
    parallel_safe = True

    def __init__(self, url: str, timeout: float = 120.0, *, metrics=None) -> None:
        self.url = url
        self.timeout = timeout
        self.next_id = 1
        self.session_id: str | None = None
        self.metrics = metrics
        self.lock = threading.Lock()

    def _decode(self, body: bytes, content_type: str) -> Any:
        text = body.decode("utf-8")
        if "text/event-stream" in content_type:
            payloads = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
            if not payloads:
                raise ToolError("MCP SSE response contained no data event")
            text = payloads[-1]
        return json.loads(text) if text.strip() else None

    def _read_events(self, response, request_id: int, deadline: float, method: str):
        received = 0
        pending = bytearray()
        data = bytearray()
        while time.monotonic() < deadline:
            chunk = response.read1(min(64 * 1024, MCP_RESPONSE_MAX_BYTES + 1 - received))
            if not chunk:
                break
            received += len(chunk)
            if received > MCP_RESPONSE_MAX_BYTES:
                raise ToolError(f'MCP response exceeds bounded memory budget for {method}')
            lines = chunk.split(b'\n')
            pending.extend(lines[0])
            for next_line in lines[1:]:
                line = pending.rstrip(b'\r')
                if not line and data:
                    event = json.loads(data.decode('utf-8'))
                    if isinstance(event, dict) and event.get('id') == request_id:
                        return event, received
                    data.clear()
                elif line.startswith(b'data:'):
                    data.extend(line[5:].removeprefix(b' '))
                    data.append(10)
                pending = bytearray(next_line)
        else:
            raise TimeoutError
        raise ToolError(f'MCP SSE stream ended before the response for {method}')

    def send(self, method: str, params: dict[str, Any] | None = None, *, notification: bool = False) -> Any:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        request_id = None
        with self.lock:
            if not notification:
                request_id = self.next_id
                self.next_id += 1
                message["id"] = request_id
            session = self.session_id
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session:
            headers["Mcp-Session-Id"] = session
        http_request = urllib_request.Request(
            self.url,
            data=canonical_json(message).encode(),
            headers=headers,
            method="POST",
        )
        try:
            started = time.perf_counter()
            deadline = time.monotonic() + self.timeout
            with urllib_request.urlopen(http_request, timeout=self.timeout) as response:
                session_id = response.headers.get("Mcp-Session-Id")
                if session_id:
                    with self.lock:
                        if self.session_id and self.session_id != session_id:
                            raise ToolError('MCP session changed during an active invocation')
                        self.session_id = session_id
                if notification:
                    # A notification has no JSON-RPC response to consume.
                    if self.metrics is not None:
                        self.metrics.record('mcp.http', time.perf_counter() - started, 0)
                    return None
                content_type = response.headers.get("Content-Type", "")
                try:
                    if "text/event-stream" in content_type:
                        decoded, size = self._read_events(response, request_id, deadline, method)
                        decode_started = time.perf_counter()
                    else:
                        body = response.read(MCP_RESPONSE_MAX_BYTES + 1)
                        size = len(body)
                        if size > MCP_RESPONSE_MAX_BYTES:
                            raise ToolError(f'MCP response exceeds bounded memory budget for {method}')
                        decode_started = time.perf_counter()
                        decoded = self._decode(body, content_type)
                except (UnicodeError, json.JSONDecodeError):
                    raise ToolError(f'MCP returned malformed JSON/UTF-8 for {method}') from None
                if self.metrics is not None:
                    self.metrics.record('mcp.http', decode_started - started, size)
                    self.metrics.record('mcp.envelope_decode', time.perf_counter() - decode_started)
        except (HTTPError, URLError, TimeoutError) as error:
            if isinstance(error, TimeoutError) or isinstance(getattr(error, 'reason', None), TimeoutError):
                raise McpRequestTimeout(f"MCP HTTP request failed for {method}: TimeoutError") from None
            status = getattr(error, 'code', None)
            detail = f', status={status}' if type(status) is int else ''
            raise ToolError(f"MCP HTTP request failed for {method}: {type(error).__name__}{detail}") from None
        if not isinstance(decoded, dict):
            raise ToolError(f"MCP returned an invalid response for {method}")
        if decoded.get("id") != request_id:
            raise ToolError(f"MCP response id mismatch for {method}")
        if "error" in decoded:
            # JSON-RPC diagnostics may contain source fragments, not merely
            # protocol metadata. Never promote the server payload to stdout.
            raise McpRemoteError(f"MCP error for {method}", 'rpc', decoded)
        return decoded.get("result")

    def initialize(self) -> dict[str, Any]:
        result = self.send(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "java-index-collector", "version": "1"},
            },
        )
        if not isinstance(result, dict):
            raise ToolError('MCP returned an invalid initialize result')
        self.send("notifications/initialized", notification=True)
        return result

    def tools(self) -> dict[str, dict[str, Any]]:
        result = self.send("tools/list")
        if not isinstance(result, dict) or not isinstance(result.get('tools'), list):
            raise ToolError('MCP returned an invalid tools/list result')
        tools = result['tools']
        if any(not isinstance(tool, dict) or not isinstance(tool.get('name'), str) for tool in tools):
            raise ToolError('MCP returned an invalid tool definition')
        names = [tool['name'] for tool in tools]
        if len(set(names)) != len(names):
            raise ToolError('MCP returned duplicate tool definitions')
        return {tool["name"]: tool for tool in tools}

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        result = self.send("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict) or not isinstance(result.get('content'), list):
            raise ToolError(f'MCP tool {name} returned an invalid result envelope')
        if result.get("isError"):
            # Error content can contain project source; never send it to logs.
            raise McpRemoteError(f"MCP tool {name} reported an error", 'tool', result)
        if any(not isinstance(part, dict) for part in result['content']):
            raise ToolError(f'MCP tool {name} returned invalid content blocks')
        texts = [part.get("text", "") for part in result["content"] if part.get("type") == "text"]
        if any(not isinstance(part, str) for part in texts):
            raise ToolError(f'MCP tool {name} returned invalid text content')
        if not texts:
            raise ToolError(f"MCP tool {name} returned no text")
        text = "\n".join(texts)
        try:
            started = time.perf_counter()
            value = json.loads(text)
            if self.metrics is not None:
                self.metrics.record('mcp.payload_decode', time.perf_counter() - started, len(text.encode()))
            return value
        except json.JSONDecodeError:
            return {"text": text}


def now_ms() -> int:
    return time.time_ns() // 1_000_000
