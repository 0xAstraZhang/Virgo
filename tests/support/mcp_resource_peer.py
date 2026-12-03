"""Resource-only MCP peer. Identical URIs on separate peers return different text."""

import json
import os
import sys
from pathlib import Path

from mcp_echo_server import reply

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    rid = request["id"]
    params = request.get("params", {})
    match request["method"]:
        case "initialize":
            reply(rid, {"protocolVersion": params["protocolVersion"], "capabilities": {"resources": {}},
                        "serverInfo": {"name": "schemas", "version": "1"}})
        case "resources/list":
            if "cursor" in params:
                reply(rid, {"resources": []})
            else:
                reply(rid, {"resources": [{"uri": "schema://local/v1", "name": "schema"}], "nextCursor": "page2"})
        case "resources/templates/list":
            reply(rid, {"resourceTemplates": [{"name": "schema", "uriTemplate": "schema://local/{version}"}]})
        case "resources/read":
            if params["uri"].endswith("/fixture"):
                with Path("resource-reads").open("a", encoding="utf-8") as log:
                    log.write(params["uri"] + "\n")
                reply(rid, json.loads(Path("resource.json").read_text(encoding="utf-8")))
                continue
            if params["uri"].endswith("/disconnect"):
                print("resource peer closed", os.environ.get("FIXTURE_MARKER", ""), file=sys.stderr, flush=True)
                sys.exit()
            if params["uri"].endswith("/binary"):
                reply(rid, {"contents": [{"uri": params["uri"], "mimeType": "application/octet-stream",
                                          "blob": "AAEC" * 20_000}]})
                continue
            text = sys.argv[1] * (40_000 if params["uri"].endswith("/large") else 1)
            reply(rid, {"contents": [{"uri": params["uri"], "text": text}]})
        case _:
            reply(rid, error={"code": -32601, "message": "unknown method"})
