"""Minimal stdio MCP server used by the tests (and as an example)."""

import json
import sys
from pathlib import Path

TOOLS = [
    {
        "name": "echo",
        "description": "Echo the given text",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
    {
        "name": "add",
        "description": "Add two numbers",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
]


def reply(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    msg["error" if error else "result"] = error or result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


class InvalidParams(Exception):
    """A JSON-RPC request error that leaves the server connection open."""


def serve(name, tools, call, *, initialize=None, after_list=None):
    for line in sys.stdin:
        req = json.loads(line)
        method, rid = req.get("method"), req.get("id")
        if rid is None:
            continue  # notification
        params = req.get("params") or {}
        if method == "initialize":
            if initialize:
                initialize(params)
            reply(rid, {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                        "serverInfo": {"name": name, "version": "1"}})
        elif method == "tools/list":
            reply(rid, {"tools": tools})
            if after_list:
                after_list()
        elif method == "tools/call":
            try:
                reply(rid, call(params["name"], params.get("arguments", {})))
            except InvalidParams as exc:
                reply(rid, error={"code": -32602, "message": str(exc)})
        else:
            reply(rid, error={"code": -32601, "message": f"unknown method {method}"})


def text_result(text):
    return {"content": [{"type": "text", "text": text}]}


def echo(name, args):
    if name == "echo":
        return text_result(args["text"])
    if name == "add":
        return text_result(str(args["a"] + args["b"]))
    return {**text_result(f"unknown tool {name}"), "isError": True}


if __name__ == "__main__":
    def capture(params):
        if len(sys.argv) > 1:
            Path(sys.argv[1]).write_text(json.dumps(params))

    serve("echo", TOOLS, echo, initialize=capture)
