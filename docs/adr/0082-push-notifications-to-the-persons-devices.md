# ADR 0082: Push notifications to the person's devices, only for what matters

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0036, ADR 0055, ADR 0079, ADR 0081

## Context

Jeeves shows what needs Christian on the dashboard, and the morning briefing (ADR 0080) sums it
up once a day. Between two looks at the app nothing tells him that a proposal waits, that
Jeeves itself has a problem or that a follow-up has come due. Christian asked on 14.12. for
desktop and push notifications, and only "for things that really matter".

## Decision

- **Web Push in the existing PWA**, no external service and no app of our own: a service worker
  (`/sw.js`, served from the root so its scope is the app), VAPID (RFC 8292) and payload
  encryption (RFC 8291) through `pywebpush`. It works on the Mac (Safari, Chrome), Android and
  iPhone/iPad when Jeeves is added to the home screen (iOS 16.4+). The VAPID key pair lives in
  the environment (`JEEVES_VAPID_*`, `manage.py vapid_keys` prints one); without it push is off.
- **What is pushed, by code, no model.** `jeeves.orchestration.push` (schedule `jeeves:push`,
  every two minutes) reads what the app already shows and has three kinds, each switchable:
  - `needs`: a new open proposal or notice under "Braucht dich" (board watches never);
  - `health`: a health notice of Jeeves itself (ADR 0081);
  - `due`: a todo due or up for follow-up today (ADR 0055) and a sent mail whose follow-up day
    has come (ADR 0079). The follow-up reminder proposal is not pushed again as `needs`.
- **Each case once.** `PushItem` holds one row per key; a key names the case and its moment (a
  proposal, a notice since it was raised, a todo for one date). A notice that comes back after
  being resolved, or a todo due on a new day, is pushed again; nothing else is.
- **Nothing floods in.** The first run records what already waits without a push (like the
  first mailbox sync, ADR 0019). While the emergency stop is on, for a kind switched off and
  while no device is set up, new cases are recorded as not sent and are not caught up later.
- **Quiet hours** (default 22:00–07:00, Europe/Berlin, editable, may be empty): nothing is
  recorded or sent; what is still open when they end goes out then. Several new cases of a kind
  in one run come as one push with a count.
- **Short and without content.** A push passes Google's or Apple's servers and shows on a
  locked screen, so its text is built by code from fixed phrases: no proposal or notice title,
  no mail subject, sender or amount. Notices name only their source ("Neuer Hinweis: KiGis"),
  health notices the check's own label. The person's own todo title is shown only if they switch
  it on. A click opens the case in Jeeves; the service worker only opens same-origin links.
- **Devices.** Several devices per person (at most `JEEVES_PUSH_MAX_DEVICES`), each switched on
  in its browser on `/benachrichtigungen/` and removable there or in the browser. The device
  label is built by code from the user agent. A device the push service reports gone (404/410)
  is deleted; a failure is counted on it and **never retried**.
- **One entry point to the push services**, `jeeves.connections.webpush`. There is no
  `Connection` row: the endpoint comes from the browser, Jeeves holds no credentials of the push
  service, its own private key is in the environment like the Sentry DSN (ADR 0039). Because the
  endpoint arrives in a request, only https endpoints on the hosts in `JEEVES_PUSH_HOSTS`
  (Google, Apple, Mozilla, Microsoft by default) are accepted, so no request goes to a host a
  caller chose.
- A push is not a write to anyone else: it reaches only the person's own devices, carries no
  content and changes nothing. So it needs no approval and does not pass the tool gate; it is
  audited per run (`orchestration.push_sent`, kinds and counts only), devices and settings per
  click.
- Both instances: the same code; each instance has its own key pair and its own devices.

## Alternatives

- ntfy (self-hosted, own app): not chosen; another service to run and its own app, while the
  PWA is already installed. Could be added later behind the same `PushItem` decision.
- Pushing every change (every proposal, every info mail, every board change): not chosen;
  notifications that come too often are switched off and then miss the one that mattered.
- Pushing from the places that create proposals and notices: not chosen; a dozen call sites
  would each need quiet hours, the emergency stop and de-duplication. One job that reads the
  same state as the dashboard keeps that in one place.
- The title of the proposal or notice in the push: not chosen; it is often model-written or
  copied from a mail and would be readable on the lock screen and pass third-party servers.
- Retrying a failed push: not chosen; the case stays visible in the app and the next case
  tries again. A retry would double a push that was in fact delivered.

## Consequences

- New models `PushSettings`, `PushSubscription`, `PushItem` (migration `orchestration 0020`),
  a new schedule (checked by the health checks like every schedule), a new dependency
  (`pywebpush`).
- Setup per instance: `docker compose exec web python manage.py vapid_keys`, put the three
  lines into `/etc/jeeves/jeeves.env` (subject e.g. `mailto:` one of Christian's addresses),
  restart web and worker, then switch on each device under Leitstand → Benachrichtigungen.
  A new key pair invalidates every device: each switches on again.
- The iPhone receives pushes only from the home-screen app, not from Safari's tab.
