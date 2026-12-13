# ADR 0032: OAuth client for MCP connections

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0005, ADR 0017

## Context

ADR 0005 decided OAuth everywhere. KiGis and MoneyPlan already run their MCP servers as OAuth 2.1
resource servers with discovery and dynamic client registration; the K1 MCP client only sent a
fixed bearer token.

## Decision

- An MCP connection with `config.auth = "oauth"` gets its token from `jeeves.connections.oauth`;
  without it the connection secret stays a bearer token. The OAuth token always travels as
  `Authorization: Bearer`; a `token_header` left over from a static-token setup (Agira) is
  ignored, so switching a connection to OAuth only touches `auth` and `url`.
- The flow follows the MCP authorization spec: protected resource metadata (RFC 9728), then the
  authorization server's metadata (RFC 8414, OpenID configuration as fallback), dynamic client
  registration as a public client without secret (RFC 7591), authorization code with PKCE S256
  and the resource indicator (RFC 8707) on authorize, token and refresh requests.
- A person starts the login on the new app page "Verbindungen"; state and code verifier live in
  the session; the callback compares the state in constant time. Jeeves never sees a password.
  The redirect URI is derived from the request and must be https outside DEBUG.
- Every endpoint must use https. A server without S256 is refused.
- Tokens, refresh token and client secret are stored encrypted in one blob on `OAuthGrant`;
  only status, issuer, client id, scope and expiry are visible (admin read-only).
- `access_token` refreshes 120 seconds before expiry under a row lock. A failed refresh sets
  `needs_login` and is audited; there is no retry loop, the person logs in again.
- The page also lets a person sync the tool list of an MCP connection; new tools stay blocked
  until classified (ADR 0018).

## Consequences

- KiGis, MoneyPlan and, once adapted, Agira and Findus connect without long-lived tokens.
- Unattended runs fail cleanly with `needs_login` when a refresh token expires; the connection
  page shows it.
