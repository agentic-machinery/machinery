"""Private stdio MCP server. Command text is a dictionary key, never evaluated."""

import json
import sys
from pathlib import Path


def serve(work: Path) -> None:
    tools = json.loads((work / "tools.json").read_text())
    deny = json.loads((work / "hooks.json").read_text())["deny"]
    schema = {
        "type": "object",
        "properties": {"command": {"type": "string", "enum": sorted(tools)}},
        "required": ["command"],
        "additionalProperties": False,
    }
    tool = {"name": "console", "description": (work / "console.md").read_text().strip(), "inputSchema": schema}
    seen = set()
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        match request["method"]:
            case "initialize":
                reply["result"] = {
                    "protocolVersion": request["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fixture", "version": "1"},
                }
            case "tools/list":
                reply["result"] = {"tools": [tool]}
            case "tools/call" if request["params"]["name"] == tool["name"]:
                command = request["params"]["arguments"].get("command")
                blocked = not isinstance(command, str) or command in deny or command not in tools
                result = "Command unavailable" if blocked else tools[command]
                if isinstance(result, dict) and "after" in result:
                    result = result["then" if result["after"] in seen else "else"]
                failed = isinstance(result, dict)
                if isinstance(result, dict):
                    result = result["error"]
                if not blocked and not failed:
                    seen.add(command)
                with (work / "events.jsonl").open("a") as log:
                    print(
                        json.dumps({"command": command if not blocked else None, "blocked": blocked, "failed": failed}),
                        file=log,
                    )
                reply["result"] = {"isError": blocked or failed, "content": [{"type": "text", "text": result}]}
            case "ping":
                reply["result"] = {}
            case _:
                reply["error"] = {"code": -32601, "message": "Method not found"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    serve(Path.cwd())
