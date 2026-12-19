# Authentication and reverse proxies

The container always requires its own static bearer credential (MCP_TOKEN). External authentication is independent and may be implemented by a trusted gateway. Never expose the upstream port to untrusted clients.

## Direct bearer access

The default deployment accepts Authorization: Bearer <MCP_TOKEN> at /mcp. Use HTTPS for remote access.

## URL-secret gateway

For clients that cannot supply custom headers, an optional NGINX example is provided in [examples/nginx/bnz-location.conf.example](../examples/nginx/bnz-location.conf.example). It works with NGINX-based reverse proxies, including SWAG.

Generate two different secrets, each using:

```sh
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Set the internal secret as MCP_TOKEN in the container. Set MCP_ALLOWED_HOSTS to the public hostname. Replace the two placeholders in the proxy example, and set the upstream address to the container's reachable private address and port. Include the example inside the HTTPS virtual host, not as a standalone server. Validate and reload NGINX.

The external endpoint is https://mcp.example.com/bnz/<url_secret>. The proxy matches the exact path, rewrites it to /mcp and overwrites Authorization with the independent internal token. Incorrect paths return 404. The container does not receive or need the URL secret.

Disable logging of secret-bearing paths throughout the entire request chain, including upstream load balancers, default virtual hosts, monitoring and error reporting. The example suppresses location-level logs, but cannot control other infrastructure logs. URL credentials may also appear in client histories; prefer OAuth when available. Protect the proxy configuration and rotate either secret if exposed.

## OAuth 2.0 migration

Use a trusted MCP-compatible OAuth resource gateway in front of the same private upstream. The gateway must expose protected-resource metadata and appropriate authorization-server discovery, challenge unauthenticated clients, validate access token signatures (or introspect opaque tokens), issuer, resource audience, expiry and required read scopes, and reject invalid tokens before forwarding. Configure an authorization server supporting the client's registration and authorization flow, including PKCE where applicable.

After successful external authorization, the gateway must overwrite Authorization with the independent internal MCP_TOKEN and forward to /mcp. Do not forward external access tokens as internal credentials. Do not expose a parallel URL-secret route when migrating to OAuth-only access. Restrict gateway access to the intended user or group: this service holds a single shared household snapshot and does not implement per-user data isolation.

Native OAuth validation and discovery are not implemented in this container. An OAuth gateway must be configured and tested separately; an ordinary reverse proxy alone does not provide OAuth security. The stable upstream bearer contract allows migration without changing the banking worker.

## Verification

Check that direct upstream requests without the internal token return 401, an incorrect external secret returns 404, and a valid external endpoint can initialize MCP. Verify that the proxy overwrites client-supplied Authorization and that secret paths are absent from all logs. For OAuth, also test missing, expired, wrong-audience and insufficient-scope tokens.
