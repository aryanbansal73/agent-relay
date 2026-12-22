"""Expose lease-scoped relay memory over MCP stdio."""
import argparse
import os

import httpx
from mcp.server.fastmcp import FastMCP


def create_server(client: httpx.Client) -> FastMCP:
    server = FastMCP("Agent Relay Memory")

    def post(path, payload):
        try:
            response = client.post(path, json=payload)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"Relay returned HTTP {exc.response.status_code}") from None
        except httpx.RequestError:
            raise RuntimeError("Could not reach the relay") from None
        except ValueError:
            raise RuntimeError("Invalid relay request or response") from None

    @server.tool()
    def search_memory(query: str) -> list[dict]:
        """Search memory available to the current lease."""
        return post("/v1/memory/search", {"query": query})

    @server.tool()
    def read_artifact(digest: str) -> str:
        """Read an artifact available to the current lease by digest."""
        return post("/v1/memory/artifact", {"digest": digest})["content"]

    @server.tool()
    def propose_handoff(handoff: dict, artifacts: dict[str, str]) -> dict:
        """Submit a handoff and its artifact contents for review."""
        return post("/v1/memory/handoffs", {"handoff": handoff, "artifacts": artifacts})

    return server


def main():
    parser = argparse.ArgumentParser(prog="python -m relay.mcp_server")
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    token = os.environ.get("RELAY_LEASE_TOKEN")
    if not token:
        parser.error("RELAY_LEASE_TOKEN is required")

    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}",
        trust_env=False,
        follow_redirects=False,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        create_server(client).run(transport="stdio")


if __name__ == "__main__":
    main()
