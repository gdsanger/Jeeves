# ADR 0100: Home Assistant is read only: house problems and a monthly energy report

- Status: Proposed
- Date: 2026-12-17
- Refines: ADR 0036, ADR 0080, ADR 0082

## Context

Christian runs Home Assistant on a Raspberry Pi at home and gave it an MCP server, the app
`ha-mcp`. It knows the electricity meter (Shelly Pro 3EM), the price helpers for drawing and
feeding in, the heating, the pool heat pump, the aquarium, the printer, the network and the
backups of Home Assistant itself. On 17.12. he asked for two things from it in Jeeves: what is
wrong in the house, in the briefing and as a push, and a monthly energy report kept privately.
A shopping list ("Milch auf die Liste") he explicitly did not want. Nothing in the house is to
be switched by Jeeves.

## Decision

- **One connection, read only.** An MCP connection with the slug `homeassistant`. Jeeves uses
  three tools, each classified *read* by a person: `ha_search`, `ha_get_state`,
  `ha_get_history`. No write tool of that server is ever classified; the connection points at
  the server's read-only full catalogue (`…/readonly/catalog/full`), so write tools do not even
  reach the catalogue. Jeeves switches, sets or deletes nothing in the house.
- **Secret in the path.** `ha-mcp` takes its credential as a path segment
  (`/private_<secret>`, or the webhook id of the Webhook Proxy app). `config.url` carries the
  placeholder `{secret}`; the secret itself is the connection's encrypted secret, accepted only
  as a plain path segment and cut out of error messages. No header is sent then. Not with OAuth.
- **House notices are a watch** (ADR 0036), built by code from two read calls
  (`Watch.collect`, `Watch.also_tools`; every tool must be read-classified, the health check
  names the one that is not):
  - `house` counts towards "Braucht dich": a binary sensor of a problem class (`problem`,
    `safety`, `smoke`, `gas`, `carbon_monoxide`, `moisture`, `heat`) that has been on for
    `problem_min_minutes` (default 10), and a Home Assistant backup (`backup_entity`) that
    failed or is older than `backup_max_hours` (default 48). An open notice stays while the
    sensor is on, even when a restart of Home Assistant resets its time. Which classes count is
    code; which entities are skipped (`ignore`) is configuration of the connection, never a
    model's choice. "Ausblenden" hides one in Jeeves until it was resolved and comes back.
  - `house-updates` is a board watch: available updates with their versions, on the house page
    and as a count in the briefing, never a push and never "Braucht dich".
- **Briefing and push.** The briefing gets its own section "Haus" (problems, update count, a
  report built in the last week); house problems are left out of its "Braucht dich" list so they
  are not shown twice. Push gets a fourth kind `house`, switchable like the others, with one
  fixed phrase ("Im Haus meldet sich eine Störung."): no device name on a locked screen.
- **Energy report by code.** Schedule `jeeves:energy` (hourly; from 1 a.m. on the first, once
  per month) reads the recorder's monthly statistics (`change`) of the import and export meters
  (`config.energy.import` / `.export`) for the last thirteen months in one call, and the current
  values of the price helpers (`price_import`, `price_export`; ct/kWh is converted). It stores
  `EnergyReport` (kWh, prices, cost, feed-in credit, previous month and same month last year) and
  indexes its text in the context with the label `privat` (kind `energy`, keywords only).
  Prices are those at build time and there is no base fee: it is an overview, not a bill. A
  failed read builds nothing and is tried again the next hour. A person can build or rebuild a
  past month on the house page or with `manage.py energy_report --month YYYY-MM`.
- **The house page** (`/haus/`) shows what is stored; a page view never calls Home Assistant.

## Consequences

- Jeeves needs to reach `ha-mcp` over the internet (Jeeves runs at Hetzner, Home Assistant at
  home). Christian runs ha-mcp as the Home Assistant integration (in-process server, HACS), not
  as the app: its connect URL is `https://<remote>/api/webhook/mcp_…`, with the aliases
  `/readonly` and `/catalog/<mode>`. How Jeeves signs in follows the integration's
  *Authentication mode*:
  - `legacy`: OAuth with the fixed Client ID and Client Secret the integration shows. Jeeves'
    connection gets `auth: oauth` and `client_id`; the Client Secret is the connection's
    encrypted secret; nothing is registered (added to `jeeves.connections.oauth` for this, a
    refinement of ADR 0032). Jeeves' callback must be on the integration's list of allowed
    OAuth callback URLs. A person logs in once in the app; refresh follows ADR 0032.
  - `ha_auth`: OAuth with dynamic registration and a Home Assistant administrator's login,
    no `client_id`.
  - `none`: the webhook id is the credential, used through the `{secret}` placeholder.
  Discovery also follows the resource's 401 challenge (`resource_metadata`, same host and https
  only), because a URL with the `/readonly/catalog/full` suffix has no well-known path. Where the
  read-only alias cannot be used, the tool gate still keeps every write tool blocked: it is never
  classified.
- New problems appear within one notice poll (five minutes) plus the minimum duration; the
  push follows within two minutes.
- The Shelly Pro 3EM sums the phases; a balancing household meter may differ slightly. The
  report says where its numbers come from.
- Steering the house (light, heating, sauna) stays out. If it is ever wanted, it comes as a
  skill with category C and a person's approval, decided in a new ADR.
- Rejected: a shopping list from Jeeves (Christian, 17.12.); a direct REST client for Home
  Assistant with a long-lived token (a second way to the same data next to the tool gate);
  letting a model pick the relevant sensors (which entity counts must not depend on a prompt).
