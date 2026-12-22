import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
from threading import Thread

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_memory_bridge_over_stdio():
    requests = []
    artifact_content = "synthetic artifact café"
    digest = "sha256:" + "a" * 64
    proposal_payload = {
        "handoff": {"summary": "finished"},
        "artifacts": {digest: artifact_content},
    }
    responses = {
        "/v1/memory/search": [{"excerpt": "tracked context"}],
        "/v1/memory/artifact": {"content": artifact_content},
        "/v1/memory/handoffs": {"status": "proposed"},
    }

    class Hub(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Authorization"], body))
            if body.get("query") == "redirect":
                self.send_response(307)
                self.send_header("Location", "/unexpected")
                self.end_headers()
                return
            if self.path not in responses:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(responses[self.path]).encode())

    async def call_tools(port):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "relay.mcp_server", "--port", str(port)],
            env={
                "RELAY_LEASE_TOKEN": "synthetic-lease-token",
                "HTTP_PROXY": f"http://127.0.0.1:{port}",
                "NO_PROXY": "",
            },
        )
        async with asyncio.timeout(20), stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert {tool.name: set(tool.inputSchema["properties"]) for tool in tools.tools} == {
                    "search_memory": {"query"},
                    "read_artifact": {"digest"},
                    "propose_handoff": {"handoff", "artifacts"},
                }

                search = await session.call_tool("search_memory", {"query": "tracked"})
                assert not search.isError
                assert search.structuredContent == {"result": responses["/v1/memory/search"]}

                artifact = await session.call_tool("read_artifact", {"digest": digest})
                assert not artifact.isError
                assert artifact.content[0].text == artifact_content

                proposal = await session.call_tool("propose_handoff", proposal_payload)
                assert not proposal.isError
                assert json.loads(proposal.content[0].text) == responses["/v1/memory/handoffs"]

                redirect = await session.call_tool("search_memory", {"query": "redirect"})
                assert redirect.isError
                assert "Relay returned HTTP 307" in redirect.content[0].text

    with ThreadingHTTPServer(("127.0.0.1", 0), Hub) as hub:
        thread = Thread(target=hub.serve_forever)
        thread.start()
        try:
            asyncio.run(call_tools(hub.server_port))
        finally:
            hub.shutdown()
            thread.join()

    assert requests == [
        ("/v1/memory/search", "Bearer synthetic-lease-token", {"query": "tracked"}),
        ("/v1/memory/artifact", "Bearer synthetic-lease-token", {"digest": digest}),
        ("/v1/memory/handoffs", "Bearer synthetic-lease-token", proposal_payload),
        ("/v1/memory/search", "Bearer synthetic-lease-token", {"query": "redirect"}),
    ]
