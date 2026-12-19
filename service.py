"""Authenticated Streamable HTTP entry point with independent upstream bearer authentication."""
import hmac
import os
from pathlib import Path

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse

from server import mcp


def build_app():
    token = os.environ.get("MCP_TOKEN")
    if token is None:
        token = Path(os.environ.get("MCP_TOKEN_FILE", "/run/secrets/mcp_token")).read_text().strip()
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise RuntimeError("Configure a private MCP bearer token of at least 32 characters.")
    expected = ("Bearer " + token).encode("ascii")
    hosts = ["127.0.0.1:*","localhost:*"] + [x.strip() for x in os.environ.get("MCP_ALLOWED_HOSTS","").split(",") if x.strip()]
    if "*" in hosts:
        raise ValueError("Use explicit public or LAN hostnames.")
    mcp.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
            allowed_hosts=hosts, allowed_origins=["https://" + h for h in hosts if "*" not in h])
    mcp.settings.stateless_http = True
    inner = mcp.streamable_http_app()

    async def app(scope, receive, send):
        if scope["type"] == "http":
            if scope["path"] == "/healthz" and scope["method"] == "GET":
                return await PlainTextResponse("ok")(scope,receive,send)
            # Never trust a URL secret or forwarded identity as upstream authentication.
            values = [v for k,v in scope["headers"] if k.lower() == b"authorization"]
            if len(values) != 1 or not hmac.compare_digest(values[0],expected):
                return await PlainTextResponse("Unauthorized",401,headers={"WWW-Authenticate":"Bearer"})(scope,receive,send)
        await inner(scope, receive, send)
    return app


if __name__ == "__main__":
    os.umask(0o077)
    uvicorn.run(build_app(),host="0.0.0.0",port=8000,access_log=False)
