"""Real stdio peers for MCP discovery, process lifecycle and result tests."""
import json
import os
import sys
import time
from pathlib import Path

from mcp_echo_server import InvalidParams, serve, text_result


def tool(name, description=None, *, properties=None, readonly=False):
    entry = {"name": name, "description": description or name,
             "inputSchema": {"type": "object", "properties": properties or {}}}
    if readonly:
        entry["annotations"] = {"readOnlyHint": True}
    return entry


def report(name, _args):
    with Path("dispatches").open("a") as log:
        print(name, file=log)
    return json.loads(Path("response.json").read_text(encoding="utf-8"))


def ping(_name, args):
    if args.get("fail"):
        raise InvalidParams("Invalid params: bad argument")
    return text_result(str(os.getpid()))


def crash(_name, _args):
    print("mcp-real-stderr-sentinel: fatal crash", file=sys.stderr, flush=True)
    sys.exit(2)


def sleep(_name, _args):
    time.sleep(5)
    return text_result("late")


def exit_after_list():
    time.sleep(0.25)
    sys.exit(0)


def run(scenario):
    match scenario:
        case "report":
            serve("report", [tool("report", "Read the report")], report)
        case "schema":
            tools = [tool("good"), tool("bad", properties={"x": {"type": 42}}),
                     tool("constraint", properties={"x": {"type": "string", "minLength": "1"}})]
            serve("schema", tools, lambda *_: text_result("ok"))
        case "exit":
            serve("exit", [tool("echo")], lambda *_: text_result("ok"), after_list=exit_after_list)
        case "pid":
            entry = tool("ping", "Return server PID or fail with -32602",
                         properties={"fail": {"type": "boolean"}}, readonly=True)
            serve("pid", [entry], ping)
        case "crash":
            serve("crash", [tool("boom", "crash on call", readonly=True)], crash)
        case "collision":
            prefix = sys.argv[2]
            tools = [tool(prefix + "alpha", "alpha"), tool(prefix + "beta", "beta"),
                     tool("foo.bar", "dot"), tool("foo_bar", "under"), tool("secret_admin", "excluded")]
            serve("col", tools, lambda name, _: text_result(name))
        case "slow":
            serve("slow", [tool("sleep")], sleep)
        case "tagged":
            tag = os.environ["SERVER_TAG"]
            delay = float(os.environ["HANDSHAKE_DELAY"])
            serve(tag, [tool("update", f"update {tag}")], lambda *_: text_result(tag),
                  initialize=lambda _: time.sleep(delay))
        case _:
            raise ValueError(f"Unknown MCP test scenario: {scenario}")


if __name__ == "__main__":
    run(sys.argv[1])
