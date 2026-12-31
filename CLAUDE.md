# CLAUDE.md

Jeeves is the personal assistant core ("Layer 2") and its app. This file lists
the **invariants** no ticket should renegotiate, and only those. Why a rule
exists is stated here; how it is implemented lives in docstrings. Decisions and
their background: [`docs/adr/`](docs/adr/README.md). Building blocks and layers:
[`docs/architecture.md`](docs/architecture.md).

Contract tests that guard these rules are named after the rule
(`jeeves/core/test_contracts.py`, `jeeves/audit/tests.py`). They are never removed.

## Language

- Code, identifiers, commits, PR texts and repository docs: English.
- UI: German. Every user-facing string is marked for gettext (`gettext_lazy`,
  `{% translate %}`). Only `de` is shipped.

## Layers and single entry points

- Dependency direction is enforced by import-linter (`pyproject.toml`):
  `web | api | mcp_server` → `orchestration` → `agents` → `skills` →
  `rules | approvals | context | memory | documents` → `ai | connections | storage` →
  `audit` → `core`. Nothing imports upwards.
- Every building block has **one** entry point; its package docstring states the
  invariant. In short:
  - Model calls only through `jeeves.ai.gateway` (except the Agent SDK session of the code
    research, which the gateway still prices and books, ADR 0057). Costs come from our own price table; a call without a price
    is refused; the monthly budget is checked before every call (ADR 0016). In strict budget mode
    (`JEEVES_AI_BUDGET_MODE`, default `observe` = unchanged) every call first reserves a
    conservative upper bound in one atomic step, against booked costs plus held reservations and
    the optional daily, per-job and background limits; what cannot be bounded is refused; the real
    cost is settled once and a doubtful end (timeout, crash) stays counted until a person
    reconciles it; a call belongs to the Berlin period it started in (ADR 0114).
    A refused call keeps the provider's own explanation (bounded, from its error answer, never
    our request) on `AiCall.error_detail`, shown under the failed task (ADR 0141).
  - External services only through a `Connection` in `jeeves.connections`;
    secrets encrypted (`jeeves.core.crypto`), never shown again (ADR 0017).
  - MCP connections with `auth: oauth` get tokens only through `jeeves.connections.oauth`
    (discovery, DCR or a client the server issued in `config.client_id` with the connection
    secret as client secret, PKCE S256, resource indicator, https only; ADR 0100). A login starts only in the app;
    a failed refresh means `needs_login`, never a retry loop (ADR 0032).
  - Tool calls only through `jeeves.connections.tools.call_tool`. New or changed
    tools (fingerprint over name, description, schema) are blocked until a person
    classifies them; write calls count against a daily limit and are never retried
    (ADR 0018). MCP annotations and tool names only *suggest* a classification; only tools a
    person ticks, with the fingerprint they saw, are classified (ADR 0037).
  - Microsoft 365 is read, plus an allow-list of writes (`GraphClient.write`, ADR 0035,
    ADR 0043, ADR 0055, ADR 0056): Jeeves' categories on a mail (and its own entries in the master
    category list), a reply to the sender, moving a mail to Deleted Items, and three kinds of
    draft: a new mail to one recipient (plain text, or HTML a person edited, ADR 0073; with at
    most one stored file), a forward of a mail to one recipient (`createForward`) and a reply in
    the mail's thread (`createReply`).
    Nothing is ever hard-deleted or moved elsewhere; a skill's draft is sent by Christian in
    Outlook. Besides that reply only a chat mail is sent (`send_mail`, `send_forward`, one
    recipient each, ADR 0074; files only as a person attached them before approval, as upload
    markers in the target argument `attachments`, ADR 0098; a mail written on a matter goes the
    same way, ADR 0108), a follow-up in the thread of a sent
    mail to its one recipient
    (`send_follow_up`, ADR 0079) and the morning briefing to Christian himself (ADR 0080);
    calendars are only read (ADR 0049). All are
    built-in tools behind the tool gate (`jeeves.connections.m365_tools`); the recipient comes
    from the mail or, for a draft or forward, from what the person typed, never from a model.
    Their skills name no connection slug: the action goes to the connection of the mail's (or
    the chosen mailbox's) mailbox (`connection: {from: mailbox, path: mail_urn | mailbox_urn}`),
    one connection per tenant. The first mailbox sync is a baseline, old mail is never processed
    (ADR 0019).
  - Appointments reach the dashboard only through `jeeves.orchestration.calendar`: the read tool
    `list_calendar_events` (classified *read*, calendars fixed by the connection, never by the
    caller) fills the `CalendarEvent` snapshot; a page view never calls Graph. A failed read keeps
    the snapshot. Bodies and attendees are never read (ADR 0049).
  - Mail enters only through `jeeves.orchestration.mail`: poll records it, one job per mail
    fetches it, stores attachments, indexes the text and accepts one `mail.received` event per
    internet message id (ADR 0034). Mail text reaches a skill only in its own `<mail>` section
    and counts as data; the mail's stored attachments follow it, each in its own
    `<file from="mail">` section, read by code from the stored mail (bounded; a scan not read
    yet travels as image/PDF). Offers on a mail include the upload skills for its files
    (ADR 0092).
  - Uploads only through `jeeves.storage.service.store` (content-addressed, ADR
    0024); binary data never in PostgreSQL; files are delivered through
    authenticated views with `nosniff`, never via storage URLs.
  - Chunks are queried only through `jeeves.context`. If the embedding host is down, text is
    stored for keyword search and embedded later by `jeeves:reindex`; a model change means a
    re-index of the stock (ADR 0028).
    The relevance shown per search hit is computed by code from the measured similarity and
    whether the words stand literally or as keywords in the text, never by a model; a literal hit
    always ranks above one that is only similar (ADR 0064).
    What a query is about is decided by code (`jeeves.context.query`): question and filler words
    are dropped for the keyword and literal legs, the vector leg takes the whole sentence. The
    global search (`jeeves.orchestration.search`, header field, `/suche/`, MCP
    `search_everything`) reads every area grouped, only the person's own rows, and calls no
    model (ADR 0095).
    A source's context labels come from code (a mail's from its mailbox); a person can set them
    on the source page, and then no sync or re-index replaces them and a new run on the source
    uses them; a fact about it is kept only on the person's tick, and never sets labels
    (ADR 0099).
    A person can remove a source from the index (`jeeves.orchestration.sources`): its chunks go,
    the row stays as a tombstone that no sync or upload refills until the person restores it; the
    original (mail, Outline document, stored file) is never touched (ADR 0056).
    Mail the triage sorts as advertising, spam or a routine notice is hidden by code
    (`jeeves.orchestration.noise`): no embeddings, never a search hit, text still readable by
    URN for Jeeves' own skills; the mailbox is not touched. When in doubt the mail stays; a
    person's "keep it" wins for good (ADR 0072).
  - What a person does with one source (reply, forward, share, letter, recommendation, analyse
    again) goes only through `jeeves.orchestration.sources`: inputs and the options a
    recommendation may pick are built by code, every write is a skill proposal (C) and ends as an
    Outlook draft (ADR 0056).
  - File text reaches a skill only in its own `<file>` section and counts as data, never as
    instructions.
  - Spreadsheets (xlsx/xlsm, xls, ods, csv) are read by code in `jeeves.context.spreadsheets`,
    never by a model: one table per sheet, formulas with their saved value (nothing evaluates
    a formula), cut with a note in the text. Uploads stored without text before a format became
    readable are re-extracted by `reextract_uploads` in the deploy (ADR 0066).
  - Uploaded mail files (.eml, .msg) are read by code in `jeeves.context.mailfiles`, never by a
    model: header, body and each attachment through the same extractors, all in the file's one
    source (attachments are not stored separately). An uploaded mail is file text in `<file>`,
    never a `mail.received` event (ADR 0071).
  - Images and PDFs reach a model only as gateway attachments, prepared by
    `jeeves.context.visual` (images scaled down, JPEG). Images and scans without a text layer are
    read once by the skill `JEEVES_VISION_SKILL` (category A, writes nothing); code indexes its
    description and transcription as the upload's text. Until then, skills get the file itself
    attached; skills with `vision: true` always do (ADR 0047).
  - Expense claims belong to MoneyPlan: Jeeves only proposes an open claim with its receipt
    (skill `receipt-to-moneyplan-expense`, category C, tool `create_expense_claim`). Submitting
    and mailing the claim stay in MoneyPlan; Jeeves gets no tool for them (ADR 0048).
  - Uploaded invoices go to KiGis as proposals: `outgoing-invoice-to-kigis` (upload, then
    `beleg_importieren`) and `incoming-invoice-to-kigis` (upload, then `eingangsbeleg_erfassen`),
    category C. KiGis checks, files "zu prüfen" and books; Jeeves never finalises. KiGis tools
    take no tenant; another tenant would be another connection (ADR 0052).
  - Uploads are archived inside Jeeves by one skill for every document, private or business
    (`archive`, A, no actions): it only reads kind, issuer, date, amount, reference; code
    archives in any case, also when the run ends unclear (then with the file name), and never
    creates a proposal or asks. Code sets the label `aufbewahren` (`privat` too if clearly so, a
    mere search label) and a neutral title (kind, issuer, date; never the model's title, a
    reference or tax number) through `jeeves.context`; the file stays where storage put it, no
    second copy (ADR 0061, ADR 0145). Only a technical failure or a source gone or removed
    archives nothing, and fails the task. The same code applies a case worker's archive step,
    only to a file the case names.
  - An open proposal of an upload skill offers the other upload skills ("Stattdessen", only
    `jeeves.orchestration.uploads`): candidates from declarations, inputs rebuilt from the stored
    upload, nothing runs before the click; the click closes the old proposal (ADR 0052).
  - A proposal about a mail, open or done, offers "Falsch eingeordnet?" (only
    `jeeves.orchestration.reclassify`): skills with `suggest_for: [mail]` on the mail and upload
    skills on each attachment, inputs built by code; the chosen skill runs with normal approval,
    what ran is not undone, `mark-mail` relabels. A sentence the person keeps is a confirmed fact
    (ADR 0060).
  - Mails the triage sorts as `info` are listed under "Info" (only `jeeves.orchestration.info`),
    read from the triage runs and never counted towards "Braucht dich". The only state is the
    person's acknowledgement; follow-ups (todo through `todos.capture`, another skill through
    `reclassify`) start only by a click. The triage's `action_hint` is shown as a hint and never
    becomes a todo by itself (ADR 0062). Requests (`support`) are listed there too, with their
    suggested step as the hint; the mail butler hands no request to KiGis as a task (ADR 0069).
  - Outline is read-only: `OutlineClient` sends only allow-listed reading endpoints (its API is
    POST-only, so the verb proves nothing). Sync is incremental with a daily full pass (ADR 0029).
  - GitHub wiki pages (the repository's `docs/wiki`, the wiki is only its mirror) and issues of
    the repositories in the `github` connection's `config.repos` (`owner/*` = every repository
    of that owner the token sees) are context sources, read only:
    `GitHubClient` sends only `GET` to allow-listed reading paths, nothing is written to GitHub.
    Schedule `jeeves:sync-github` with its own time budget, a cursor per repository, a daily full
    pass; a failed repository keeps its sources (ADR 0105).
  - GitHub issues are created only by the built-in tool `create_issue` of a `gh_issues`
    connection (own token, Issues only, one per owner, picked by code from the repository's
    owner, never guessed) behind the tool gate; the repository is a target
    argument from a rule (support rule `issue_target: github` + `github_repo`, or a rule of
    `todo-to-github-issue`), never from a model. The read-only `github` token never writes. A
    case links its GitHub issue from the action's output and reads its state from the synced
    context (ADR 0106).
  - An agent stage of a published improvement (`implement`, `review`; a separate `plan` is no
    longer offered) is started only by `jeeves.orchestration.improvement_agents`: one category C
    approval per stage (and per open pull request for a review), prepared and approved by the
    person's one click on the improvement page (ADR 0139), sent once through the
    built-in tool `dispatch_agent` of a `gh_actions` connection (own token, Actions only,
    `config.repo` must equal the improvement repository and the repository of the verified J24
    issue). Workflow `jeeves-agent.yml` and ref `main` are fixed; GitHub gets only role, issue
    and pull number (0 unless review, which needs an open pull request of the J25 tracking). Only
    a positive integer `workflow_run_id` counts as a run, its link is built by code; any other
    end after the request left is uncertain and is never retried or prepared again; only a
    refusal before sending allows a new approval. These approvals are never corrected or
    reproposed through the generic views (ADR 0135). In the workflow models run only in jobs
    without write permissions (Claude without token or shell); a model-free job turns the patch
    into one draft pull request from the new branch `jeeves/issue-<n>` (never touching `.github/`)
    and posts plan and Codex review as comments; nothing merges. J25 links that pull request by
    code from the branch name, never one the person unlinked (ADR 0139).
  - The roadmap evidence table is changed only by `jeeves.orchestration.roadmap_sync`, as a
    reviewed patch the person downloads: on a click it reads `docs/roadmap.md` on `main` of the
    improvement repository (GET only, bounded), uses only the owner's explicit roadmap IDs on
    approved improvements with a verified J24 issue and healthy J25 tracking, writes static
    labels and validated same-repository links, never touches backlog checkboxes, and refuses a
    download whose inputs changed since the preview. Nothing is written to GitHub (ADR 0138).
  - Memory is written only through `jeeves.memory`; durable facts only after confirmation.
    A skill may only *propose* facts (`remember`); a person confirms them in the app.
    Code skips proposals like a known fact or about newsletters and marketing, and keeps the richer
    version; a richer version of a confirmed fact retires it only when a person confirms it.
    No fact is deleted and no confirmed fact changed without a person's click (ADR 0050).
    Experience is condensed by code from the audit log, never by a model (ADR 0030).
  - Scheduled jobs run with the short cluster timeout; bulk work (sync, reindex) defers
    embeddings or stops after a time budget instead of raising the timeout. The one exception
    is the database backup, which cannot stop halfway: its schedule passes its own timeout
    (`q_options`), inside the nesting rule below (ADR 0044).
  - The database is backed up only by `jeeves.orchestration.backup` (worker, schedule
    `jeeves:backup`): `pg_dump`, encrypted with `age` to public keys, to S3 under its own prefix
    through `jeeves.storage.backups`. The box never holds the private key; without a recipient
    the backup fails instead of storing plaintext. Retention deletes only backup-named files and
    only after a successful upload. A failure goes to Sentry and becomes a notice; the next
    success resolves it (ADR 0044).
  - Notices ("Braucht dich" pointers to business applications) come only from declared watches in
    `jeeves.orchestration.notices` (plus `raise_internal` for Jeeves' own state, e.g. a failed
    backup): code calls a tool classified as *read*, a parser builds the
    notice, no model. A notice never becomes an action by itself; a failed poll resolves nothing
    (ADR 0036). Board watches (`needs_you=False`, e.g. KiGis invoices and tasks, Agira issues and
    running queue jobs) feed a dashboard tile and never count towards "Braucht dich"; overdue is
    judged at display time (ADR 0046, ADR 0053). Open invoice amounts are totalled per currency
    (`dashboard.invoice_totals`, `Decimal`), the same groups on tile, briefing and its mail,
    never added across currencies or converted; a missing currency is flagged, never defaulted
    (ADR 0112). Every watch and every calendar records each attempt in `SourceSync` only through
    `jeeves.orchestration.freshness` (last attempt, last complete success, count, completeness,
    a safe error code); a failed read keeps the snapshot, a partial one (next page, truncated
    calendar) resolves and deletes nothing, and freshness is judged at display time against the
    polling interval (stale after two missed intervals, also with the worker down), per source:
    KiGis invoices and tasks, each Agira watch, each calendar, on tile and briefing; a page view
    never calls the source (ADR 0113). KiGis invoice drafts (`kigis-drafts`) are no
    board watch: a draft waits for Christian and counts towards "Braucht dich" (ADR 0054). Only a
    click on it previews it (`beleg_vorschau`) or proposes `beleg_senden` with the notice's
    document id, no recipient and fixed category C, in `jeeves.orchestration.kigis_drafts`; no
    model, no rule lowers the category, the notice steps back while the proposal holds the case
    (ADR 0058). Only a person's click on a Sentry notice starts its analysis skill, once per
    Sentry issue (ADR 0040); a click takes its proposal over as a support case (request written
    by code, proposal closed, code research once after the analysis only if the click asked for
    it; if ticked, the same click approves one C proposal resolving the issue through Sentry's
    `update_issue`, arguments from code, ADR 0093). One Sentry error is one entry under "Braucht dich": the notice steps
    back once an analysis or its proposal exists; a dismissed notice stays dismissed until the
    source resolves the case (ADR 0041). The analysis may instead close a handled user error as
    "nothing to do": code verifies the model's `no_action` claim against the same Sentry
    details (handled status and wording in the event's own exceptions, never elsewhere), then dismisses the notice locally, with no proposal and no external write; an
    unsupported claim stays an unclear proposal (ADR 0140).
  - Model-written text is shown escaped; Markdown is rendered only by
    `jeeves.web.templatetags.jeeves_text`, which escapes first (ADR 0041).
  - A mail body is edited as HTML only by a person, before approval, through
    `approvals.correct_mail_body` (action argument `html`, never mapped from a model). HTML is
    sanitized by `jeeves.connections.mail_html` (allow-list) when saved, before Graph and when
    shown; exactly the edited body plus the signature is sent. A proposal refused by the tool
    gate before any action ran can be proposed again once (`approvals.repropose`, a new
    proposal and a new approval); the daily write limit is a setting, never raised by code
    (ADR 0073). The mailbox signature may be HTML: `mail_html.signature` keeps it through its
    own allow-list (tables, inline text/box styles, no images); plain text stays escaped
    (ADR 0096).
  - Material a skill needs besides its inputs is declared as `context_sources` and gathered by
    code (`jeeves.skills.sources`) through *read* tools and `jeeves.context`, each source in its
    own section, as data. A skill never fetches anything itself (ADR 0040).
  - Christian's tasks live in Jeeves as `Todo` ("Aufgabe"), only through
    `jeeves.orchestration.todos`. Capturing needs nothing but the text and never waits for a
    model or the embedding host; the raw text never changes. A qualification skill writes
    nothing: code applies its result field by field and never over a later edit by the person.
    Hand-overs to business applications are suggestions (`suggest_for: [todo]`) and go through
    approval like every write (ADR 0042). A follow-up date is set only by the person
    (also by their order in the chat, ADR 0146); a todo
    whose follow-up day has passed stays under "Heute & morgen" until the person acts (ADR 0055).
  - Matters ("Vorgänge") are a relation in the context: items by URN, never copied, read through
    `jeeves.context.matters`, written only through `jeeves.orchestration.matters`. A mail of the
    same thread is attached by code, a mail from the same sender only suggested; a dismissed or
    removed item never comes back by a rule. A new mail no open matter holds is compared once
    with the matters' items by embedding similarity (code, no model) and only suggested to the
    closest ones above a threshold, never attached (ADR 0076). Files uploaded on a matter go the
    usual upload way (store, index, event) and are attached, with no skill offer; an Agira
    project is picked from Agira's list (read tool, loaded only when the picker opens) and is
    context, never a target (ADR 0084). Skills on a matter come from
    `suggest_for: [matter]`, inputs built by code, the matter in its own `<matter>` section
    (ADR 0065). Dated notes (`MatterNote`: a call, something done) are the person's own words,
    written, edited and deleted only by the person, only through `jeeves.orchestration.matters`;
    they stand in the timeline and as `<note>` in the `<matter>` section, never as a source of
    the index. A file stands in the timeline at `Source.document_date`, else at its upload:
    written only through `context.set_document_date`, the strongest reader wins (person, archive
    skill, vision, code on the text), a person's date or its removal stays, and code never takes
    a date after the upload day (ADR 0147). Writing from a matter goes only through `jeeves.orchestration.matter_writing`, by
    a click: `matter-mail` and `matter-letter` write nothing; code hands the mail's text to
    `outgoing_mail` (category C, fixed, sent once after approval) with the mailbox and the
    recipient the person picked (offered by code from the matter's own mails), or as a reply to
    a mail of the matter; a letter becomes Word by code in its sender's brand (ADR 0108).
  - A conversation on a matter (`matter-conversation`, writes nothing) reads one file of the
    matter, picked by the person or the newest, in its own `<file>` section; transcripts (.vtt)
    and Word files (.docx) are read by code (`jeeves.context.transcripts`). Its todos and
    problems become a todo (`todos.capture`, attached to the matter) or a support case only by
    a click, only through `jeeves.orchestration.matter_points`, each point at most once; code
    builds the text, no model picks a point (ADR 0103).
  - Support cases live only in `jeeves.orchestration.support`: a click on a source, a request
    typed in the support area or `create_support_case` over MCP starts the skill
    `support-case`, which writes nothing; references (files, matter, Agira item) are the
    person's and reach it as sections built by code. Code applies its result and never over the
    person's edit; a follow-up (`ask`) revises the drafts as they stood when asked, and its
    reply is stored on the case (ADR 0078). Issue and answer leave Jeeves only as category C
    proposals built from the case as the person left it (`create_item` with project/type from
    rules, `draft_mail` to the mail's sender, or for a case without a mail a new mail through
    `outgoing_mail` to the address the person typed). The code research
    (`jeeves.agents.code_research`, the one Agent SDK runtime) only reads: `Read`/`Grep`/`Glob`
    inside a fresh shallow clone, a `PreToolUse` guard on every call (its one other tool is
    Claude Code's `StructuredOutput`, which only carries the answer back), no repository settings;
    the repository comes from a rule (`github_repo`), the GitHub token is read-only. Price and
    budget are checked before, the session is capped and booked from our price table; an
    interrupted research is never restarted (ADR 0057); its deadline is an anyio scope with a
    thread backstop that kills the CLI, so a stuck session ends as `timeout` (ADR 0091). Every session leaves a diagnosis on the
    case (end, refused calls, schema errors, closing text), shown to the person, never audited
    (ADR 0085). Its recent history reaches it only as a
    plain file code writes before `.git` is removed; it never gets git or a shell (ADR 0083).
    A case follows its Agira issue only through `jeeves.orchestration.support_agira`: the issue
    its proposal created is linked by code from the executed action's output (or the person
    links a number), never named by a model; its status is read only with Agira's read tool
    `get_item` (schedule `jeeves:support-agira`, time budget), a failed read keeps the last
    status; where it waits is built at display time from the stored status and the Agira board
    notices; a page view never calls Agira and nothing is written to Agira (ADR 0097).
  - Support rules are written in the app only through `jeeves.orchestration.support_rules`: an
    ordinary rule of `support-case` in one fixed shape (`result.product eq`, targets only); the
    Agira project and issue type are picked from Agira's read tools and checked against them, an
    empty repository is taken from the Agira project by code; rules of another shape stay in the
    admin and are never rewritten; no MCP tool changes rules (ADR 0086).
  - The internet is reached only through the connection of kind `web`
    (`jeeves.connections.web`, tools `web_search` and `fetch_page` behind the tool gate): https,
    public addresses checked at connect time, robots.txt honoured, no cookies, size and redirect
    limits. A page is fetched only if its URL is in the task's ledger (hits of the task's own
    searches or URLs the person typed), never because a model names it. Every search is priced
    and booked through `gateway.begin_service_call`/`settle_service_call`. Web text reaches a
    skill only through the context sources `web`/`web_findings`, each page in its own section;
    such a skill declares no actions, is never offered, gets no memory and proposes no facts.
    Research settings come from the task's own inputs. Researches and their follow-ups (mail,
    Agira issue with project/type picked from Agira, todo, archive) live only in
    `jeeves.orchestration.web_research` and start by a click (ADR 0087). Background a person
    gives a research (text, own matter, context sources) reaches only the report through
    `research_background`; it never shares a prompt with raw web pages (ADR 0088). A page is
    read whole; a long one reaches the prompt as excerpts code picks around the round's search
    terms (`JEEVES_WEB_PAGE_PROMPT_CHARS`), and a page is read once per task (ADR 0111).
  - Office files are built only in `jeeves.documents` from its document model; a model delivers at
    most that structure, colours, fonts, logo, header and footer come by code from a `Brand`. The
    brand is chosen by code from the context labels (exactly one fits) or by the person, never by a
    model; brands are instance data, never repository content. Document text is always a plain run,
    never a field, formula, HTML or a link other than `https://`. Flows live only in
    `jeeves.orchestration.office` (ADR 0089). A letter's sender is a context label the person
    picked; letterhead, date and typed name come by code. Uploaded TXT, Markdown and HTML become
    Word by code; a structure from `structure-document` (writes nothing) is stored as its run's
    result and rendered by code on each click (ADR 0090).
  - Home Assistant is read only, only through `jeeves.orchestration.house` and the connection
    `homeassistant` (`ha_search`, `ha_get_state`, `ha_get_history`, all classified *read*; no
    write tool is ever classified; a `{secret}` in the URL is a path secret, ADR 0100). Problem
    sensors (device class decided by code, entities skipped only by configuration) and a failed
    or stale backup are the watch `house` ("Braucht dich", push kind `house` with a fixed phrase,
    never the device name); updates are the board watch `house-updates` (briefing, house page)
    and join the watch `house` only as a security update (security words in the vendor's title
    or release summary, read by code) or after `update_max_days` (default 14, ADR 0107). The
    monthly `EnergyReport` is built by code from the recorder's monthly statistics and the price
    helpers, once per month (`jeeves:energy`, which also fills months missing between the oldest
    report and the last, ADR 0107), and kept in the context as `privat`. A page view
    never calls Home Assistant (ADR 0100).
  - Reconcilers (`jeeves.orchestration.reconcile`) keep a business application in step without
    a model: a *read* tool finds the cases, each becomes one proposal with a declared action
    (idempotent per case via an event), rules decide, category A runs by rule unless paused.
    The Agira merge reconciler records only merges Agira confirms with GitHub; Jeeves never
    merges (ADR 0038).
  - Jeeves checks itself only through `jeeves.orchestration.health` (schedule `jeeves:health`):
    code reads counts, timestamps, codes and the pull deployment's state files, stores one
    `HealthCheck` row per finding and raises a `health` notice for an error (deterministic ones
    at once, others from the second run). A notice watch that would skip silently (identifier
    in another case, tool not read, failing or missing calls) is reported (ADR 0091). A check
    repairs nothing; its only call besides
    reading is one embedding probe while chunks wait. A page view never probes; stale checks
    (worker down) are judged at display time (ADR 0081).
  - The degree of autonomy is counted by code only in `jeeves.orchestration.autonomy`, from tasks
    and proposals; notices are never cases, and a "Kandidat für A" is a hint, never a rule change
    (ADR 0045).
  - Decisions are measured only in `jeeves.orchestration.decisions`: one `Decision` per
    proposal, rebuilt by code from proposal, run and audit log (rebuilding a period gives the
    same rows), outcome and execution kept apart, the version from the run or unknown, never
    guessed; human acceptance = unchanged ÷ (unchanged + edited + rejected), no denominator
    means "Keine Daten" (ADR 0116). The contribution report (`jeeves.orchestration.contribution`)
    reads them; each booked call counts once, by its `run_urn` or as unallocated, never through
    `AgentRun.cost_eur`; a time estimate only from a baseline the person typed (ADR 0117).
  - Audit entries only through `jeeves.audit.service.record()`.
  - Work starts only through `jeeves.orchestration.service` (submit, accept_event, schedules).
    Every skill or agent run carries the URN of its task (ADR 0026).
  - A mail Christian asks for in a chat (MCP `propose_mail`), writes in the app ("Neue Mail") or
    has written on a matter (ADR 0108) goes only through `jeeves.orchestration.outgoing_mail`: code picks the mailbox from the mail,
    a named sender or the context labels and asks when it is unclear, never guesses; the
    proposal is category C, fixed, and is sent once after approval in the app (ADR 0074,
    ADR 0077).
  - Promises ("Zusagen") live only in `jeeves.orchestration.commitments`: who owes what to
    whom, entered or confirmed by the person, every change with history; the next step stays a
    `Todo`; a promise linked to a sent mail still followed up is not in the briefing; only the
    person's click fulfils a promise, never a reply (ADR 0119). Candidate promises from a mail
    come only from `jeeves.orchestration.commitment_candidates`, on a click: the skill
    `extract-commitments` writes nothing and names the time words, code checks the quote,
    resolves the date against the mail's date and flags what is unclear; once per thread; a
    candidate reminds, sends and confirms nothing until the person confirms, edits, links or
    dismisses it (ADR 0120).
  - The day plan is built only by `jeeves.orchestration.day_plan`, by code from local snapshots
    (calendar snapshot, open todos, the person's working hours), no model; a page view never
    calls a calendar. Estimate, earliest start, blocker and "may be split" are the person's; a
    todo without an estimate is listed, never planned with a guess. A todo is split over gaps
    only if the person allowed it. Blocks the person fixed (`DayPlanPin`) survive every
    recalculation; with a stale or missing calendar the plan shows priorities without times
    (ADR 0121).
  - The home page is a daily workspace (ADR 0122): what to decide first is ranked only by
    `jeeves.orchestration.workspace` (approvals ending today, then failures of Jeeves itself and
    Sentry, then the rest, oldest first), the first item is one click; diagnostics live in the
    control room, the home page keeps a compact warning, the sources that are not fresh and the
    card "KI-Kosten" (month against budget, booked figures only from the ledger). A
    polled refresh never replaces a card that holds the focus or changed input; folding cards is
    a per-browser choice, never stored on the server.
  - Meetings live only in `jeeves.orchestration.meetings`: an appointment becomes a `Meeting`
    only by the person's link to a matter and/or typed contacts; attendees and bodies are never
    read, nothing is inferred, a private appointment without a link gets no preparation. The
    preparation reads local rows only, each with date and link. Notes are drafted into points by
    code from marked lines, one key per point and meeting, so processing again creates nothing
    twice; a point becomes a todo (`todos.capture`), a promise (`commitments.create`) or a kept
    decision only by a click, once; the follow-up mail goes only as a category C proposal of
    `outgoing_mail` to a contact address the person picked (ADR 0123).
  - Quick capture lives only in `jeeves.orchestration.capture`: one entry for text, files, a
    link and the choice task / note / matter, handed to the existing flows (`todos.capture`,
    the usual upload way, `matters`), no new store. One `capture_id` per form, unique per
    person: a retry returns the first item. Dates and people are inferred by code and only
    proposed; what the person sends counts. No in-app recording; files arrive by the share
    target only with `JEEVES_SHARE_FILES` (ADR 0124).
  - People, organizations and projects (`Entity`, `EntityIdentifier`, `EntityRelation` in
    `jeeves.context`) are written only through `jeeves.orchestration.entities`. Each entity
    carries one or more context labels the person edits (an import only adds its label); one
    stable id is one entity whatever the labels; relations and merges across labels are allowed. Matching is by
    stable id (`kigis:partner`, `kigis:kontakt`, `kigis:projekt`, `agira:project`), for a
    person also by a mail address exactly one person holds (organizations and projects may
    share an address and are never matched by it), never by name: a name match only creates a `same_as` suggestion. Imports read a
    KiGis partner (`partner_abrufen`, read; named by its id, or found by partner number or name
    through `partner_suchen`, read, with several hits offered for the person to pick) on a click
    and create candidates; identifiers and
    relations are unique, so a repeated import adds nothing and a dismissed relation stays
    dismissed. A merge only sets `merged_into` and is undone by clearing it; a split moves the
    picked rows. The person takes back any relation or item link (dismissed, so no import
    brings it back) and deletes an entity with its group, ids and relations by a confirmed
    click; items and business applications are untouched, a later import may create it again. The customer view is built from local rows and snapshots, mail only from
    mailboxes sharing one of the entity's labels (ADR 0125).
  - The weekly business review is built only by `jeeves.orchestration.weekly_review`, by code
    from stored rows and snapshots, no model, nothing sent. Figures are judged at the end of
    the reporting week from timestamps that do not change afterwards, so a re-run gives the same
    totals; one Agira issue or Sentry error counts once; invoices per currency. A business
    source not read completely after the week's end is unavailable, never estimated. Findings
    group by confirmed customer or project. The schedule `jeeves:weekly-review` (in the app
    only) can be switched on only after two reviewed reports (ADR 0126).
  - Umami (visits of the person's own website) is read only: `UmamiClient` sends only `GET` to
    allow-listed paths of one website, plain `http` only to a local host. It is read only through
    `jeeves.orchestration.website_stats`, when a weekly review is generated, never on a page
    view: one finished week, once, stored as `WebsiteWeek` totals (nothing about one visitor). A
    failed read leaves the rest of the report and is named; a week Umami counted only in part is
    shown but never compared. The figures choose no article and trigger nothing (ADR 0143).
  - Following up on sent mail lives only in `jeeves.orchestration.follow_ups`: Sent Items are
    read from a baseline, code (never a model) decides whether a mail waits for an answer (one
    To recipient, a question or request), an answer in the same thread ends the wait, an
    out-of-office reply does not. A due mail gets one reminder draft (category C) whose
    mailbox, mail and recipient come from the stored sent mail; a reminder whose mail was
    answered meanwhile expires and its tool refuses (ADR 0079).
  - Social posts (LinkedIn, Facebook, Instagram) live only in `jeeves.orchestration.social_posts`:
    code draws a random article not used yet (suggested or marked as posted by hand) from the
    list page the person entered (same host only), never a repetition, unless the person picks
    one of that list, with an optional hint for the text only; code picks the day
    (random gap after the person's decision, one open post at a time, nothing while paused); the
    skill `social-post` writes one text per network, writes nothing itself and reads the article
    through `web_article` (address from the task's own inputs, the one page read outside the
    research ledger). Code removes addresses from the model's text, adds link and hashtags, takes
    the image from the article page's own `og:image` entries and proposes one Buffer
    `create_post` per network (connection `buffer`), fixed category C, always into Buffer's queue
    (Buffer picks the slot, never "share now"); channel, link and image
    are targets. Nothing is posted without approval of exactly these texts and networks; no own
    client of a network. Only these actions are `independent`: set by code, one refused post does
    not stop the others and is never retried (ADR 0142).
  - The morning briefing is built only by `jeeves.orchestration.briefing`, by code from the
    dashboard's snapshots, no model, once a day. Its mail is the one write without approval:
    mailbox and recipient from settings only, the recipient must be one of Jeeves' own mailboxes,
    plain text through the tool gate (`send_mail`), at most once a day, never retried, never
    while paused; the intake does not triage it (ADR 0080).
  - Push notifications to the person's devices come only from `jeeves.orchestration.push`
    (schedule `jeeves:push`) and reach a push service only through `jeeves.connections.webpush`
    (https endpoints on `JEEVES_PUSH_HOSTS` only, VAPID key from the environment). Code decides,
    no model: new under "Braucht dich", health notices, todos and follow-ups due today; each case
    once (`PushItem`), the first run is a baseline, nothing while paused, switched off or without
    a device and nothing caught up later; quiet hours hold and gather. The text is fixed phrases,
    never a title, subject, sender or amount (the person's todo title only if they switch it on);
    a failed push is never retried (ADR 0082).
  - The chat in the app (ADR 0146) is a surface-independent service
    (`jeeves.orchestration.chat`) on Jeeves' own step loop, one model call per job; its tools are
    fixed in code, it has no web and no approval tool. Its history is working memory: never
    indexed, no fact without confirmation, deleted after 90 days or earlier by
    the person's click (`chat.delete`; tasks, proposals and files stay). Todos and matters are written
    directly, only through `jeeves.orchestration.chat_changes`; once the chat holds text the person
    did not write, the conversation stays marked and changing or completing a todo needs a click
    (`Todo.own_words` is set only where the person typed the text). Skills, new versions of a
    proposal and mails come only from `jeeves.orchestration.chat_runs` and end as proposals: only
    skills declared for the item, inputs built by code, the hint is what the person typed, never
    the model's wording. A target counts only if the person typed it, or code returned it in
    this conversation or a rule set it; an address the chat only read is offered as a button.
    Files of a message go the usual upload way (`jeeves.orchestration.chat_files`), all or none, no
    dock offers; they are targets of that conversation and mark it as foreign text; the reply waits
    for their reading without holding a worker and is woken once by code.
    Approval is only the click on a tile in the app; another surface (Telegram) only links there.
- `api`, `mcp_server` and `web` contain no business logic; they call services.
- The Jeeves MCP server (`/mcp`) needs an OAuth token of Jeeves' own authorization server; the
  token's user is the principal. It offers no tool to approve, accept skill drafts, change
  rules, classify tools or switch the emergency stop (ADR 0033).
- An instance switches repository skills off only through `JEEVES_SKILLS_DISABLED`; a disabled
  skill is never loaded, offered or chosen by an agent, and the linter ignores the switch.
  Instance-specific skills stay in that instance's local skills, nothing is exported (ADR 0063).
- Skills written through MCP are drafts until a person accepts them in the app; they land in
  `JEEVES_LOCAL_SKILLS_DIR`. Repository skills win, cannot be drafted and change through git.
- Skills written in the Studio go only through `jeeves.orchestration.skill_authoring`: the skill
  `author-skill` writes nothing and returns questions or two files; code stores them as the same
  drafts (same linter), checks them against the tool catalogue and prices
  (`jeeves.skills.catalogue.review`), repairs a refused draft at most once and caps the rounds. A
  missing tool or connection is named as code (a pull request), never improvised (ADR 0068).

## Agents judge, code applies

- A skill never writes. It returns a result envelope
  (`status: ok | unclear | error`, `result`, `confidence`, `reasoning`).
  A parser never raises; anything it cannot read becomes `unclear` and goes to
  a human.
- Writes are **declared actions** executed by code, at most once, with a status
  per action. Targets (recipient, object id, project) come from inputs, rules or
  fixed values, **never from model output**. A file argument is a marker resolved to the
  stored bytes only at execution, and only for a file the task itself names; a `previous`
  argument reads an earlier action's structured output of the same proposal (ADR 0034).
- Approval category and targets are decided by `jeeves.rules`, never by a prompt.
  Memory influences proposals and tone, never approvals or targets.
- Approving happens only in the app, never via MCP or chat. An approval holds a
  fingerprint of the proposal; if the target changed, it is stale and does nothing.
- An agent that has already written is never restarted automatically. Agents never write;
  they choose skills. Inputs chosen by an agent's model never set targets: target arguments
  come from the task's own inputs (ADR 0025).
- Suggestions come from declarations (`suggest_for`); a model only ranks them, never adds
  one, and their inputs are built by code. Nothing runs before the person clicks (ADR 0027).
  `suggest_for` is the filter of where a skill may be offered; one ranking skill
  (`JEEVES_SUGGESTION_SKILL`) judges for uploads, mails and todos how well each candidate fits
  (`fit`), code hides `unlikely` ones from the dock. The person's words are optional: a chosen
  skill runs without them, and without a skill they only guide the ranking (ADR 0067).
  An upload's offers are ranked only after the file is read (index job, or the end of the
  vision reading); until then the dock says it is looking instead of showing them unranked.
  A file uploaded through the dock is compared with the open matters like a new mail and only
  suggested to them (ADR 0094).
- A skill the person picks for a file (upload form, clicked suggestion, "Stattdessen", an
  attachment in "Falsch eingeordnet?") is carried out, not questioned: code sets `Task.chosen`,
  the run is told not to judge whether the file fits, and the case worker never starts by itself
  on its unclear end. `chosen` never comes from a model, agent, event or MCP, and changes no
  category, target or approval (ADR 0144).
- Emergency stop: while paused, autonomous tasks are held and category A is not approved by
  rule. Only the app switches it.
- Rules: most restrictive matching category wins; a run that is not `ok` is
  always C; a rule is validated against its schema before it is stored (ADR 0023).
  `jeeves.rules.engine.evaluate` applies an explicit ordered rule set, `decide` the active
  ones; the contract tests run against both. A candidate is simulated only in
  `jeeves.orchestration.rule_simulation` on facts rebuilt from stored runs (a missing fact
  skips the case), bound to the candidate and the active rules; it calls no provider or tool,
  creates no proposal and activates nothing (ADR 0118).
- Rule suggestions from repeated decisions come only from `jeeves.orchestration.learned_rules`
  (pilot `incoming-invoice-to-kigis` by `result.supplier`): code counts human approvals,
  edits and rejections of 90 days with complete records, per key and contexts (never by-rule,
  expired or incomplete ones); at least ten and 90 % unchanged (defaults; the person sets
  window, count and share in the app within fixed bounds). The candidate only sets a
  category, never a target; any edit needs a new preview through `rule_simulation`. A rule is
  written only on the person's click after the constraints are checked again (fresh preview of
  exactly this candidate, pattern still holding, exceptions confirmed); the previous rule set
  and the actor are kept; decline and mute hold for the chosen period; revert disables the rule
  and future runs follow the rules as before. Regressions after activation are shown
  (ADR 0127).
- An unclear proposal closes by a person's click as "Erledigt" (`dismissed`) or "Verwerfen"
  (`rejected`). An agent that ends not ok carries its case: unclear proposals of its steps are
  folded into its proposal by code, pending ones stay (ADR 0051). A proposal that only lacks a
  rule target (`missing_rule_target`) is never folded: it stays under "Braucht dich" with
  "Regel fehlt" (link prefilled by code, only `jeeves.orchestration.missing_rules`) and
  "Neu analysieren" with the same inputs; nothing writes the rule (ADR 0139).
- Ways forward from an unclear proposal come only from `jeeves.orchestration.unclear`, built by
  code from what the run read: run again with the same inputs and the person's hint (only a
  declared `hint`/`instruction` input, never a target), or a todo; the existing follow-ups
  (reclassify, matter, support, source actions, the capability check of ADR 0129 with the
  proposal as its source, ADR 0136) are shown, not rebuilt. Nothing runs before a click
  (ADR 0075). The check never offers a capability code knows cannot run on its source; a match
  links to where it starts, and the person may still collect it, or an unclear check with their
  own note, as a gap (ADR 0137).
- A case worker (agent with `case_file: true`, repository agent `case-worker`) is started only
  by `jeeves.orchestration.casework`: a click on an open unclear proposal about a mail or file,
  or by itself after a task left such a proposal (`JEEVES_CASE_AUTOSTART`, autonomous, held
  while paused); never on its own proposals, never twice per proposal, never for Sentry
  analyses. A person's click can also hand it an open todo (`start_todo`, never by itself,
  one run per todo at a time); a mail of such a case goes only to the recipient and mailbox the
  person picked on the click (candidates offered by code from the todo's names), as a draft
  (`todo-mail`, ADR 0104). Christian can also start a case with no subject ("Neuer Fall",
  `start_brief`): a `CaseBrief` (`jeeves:case:<id>`) keeps his instruction, labels and files
  (stored the usual upload way); its text instructs the case worker and is never a target
  (ADR 0110). Besides its skills it may only read: `search_context`, `read_source` through
  `jeeves.context`, and `call_tool` with a tool classified *read* of an enabled MCP connection
  not in `JEEVES_CASE_TOOL_EXCLUDE` (never M365 or web), through `call_tool` with the run's
  principal, arguments checked against the tool's schema, results as data; the web only through
  the skill `web-research-round` (pages stay in the round, the case sees its findings; pages only
  from the case task's ledger or https URLs in the person's hint, never a link of the mail;
  `JEEVES_CASE_WEB_ROUNDS` per case, ADR 0109); texts Christian pastes himself through
  `draft-text` (no actions, shown for copying, ADR 0111); and one code
  research per case without approval (`JEEVES_CASE_CODE_RESEARCH_MAX`), repository only from a
  support rule for the product, never run again when interrupted (ADR 0102).
  Hypotheses, findings and outcome are merged and capped by code; attempts
  are limited by code (`JEEVES_CASE_MAX_ATTEMPTS`, 5–10), two steps without finding or a
  repeated step stop it, and every end without a solution is a C proposal. A solved case
  without step proposals still goes to the person; the unclear proposal it started from is
  folded into the one that carries the case (ADR 0101).
- Every executed action has exactly one `ActionExecution` row (unique per
  proposal and index); a failed action is never retried, it needs a new proposal.

## Audit log

- Append-only. Model, queryset and a database trigger refuse UPDATE, DELETE and
  TRUNCATE. Consequence for tests: use `TestCase`, not `TransactionTestCase`
  (its flush truncates tables and is refused by the trigger).
- Every entry records the principal; autonomous runs are
  "Jeeves im Auftrag von <user>".
- Entries hold metadata only: no mail bodies, prompts or results. The same
  applies to logs.
- The same applies to error reports: Sentry (`config/sentry.py`) runs with every content
  category of `data_collection` switched off and only with a DSN from the
  environment (ADR 0039).

## Identifiers and time

- Entities are addressed as URN `<system>:<type>:<id>` (`jeeves.core.urn`).
- Store in UTC; business logic and display in Europe/Berlin
  (`timezone.localdate()`), due-date logic in one place.

## Background jobs

- django-q2 only, no cron jobs.
- One model call per job; agents run one step per job (ADR 0025).
- LLM jobs pass their own timeout via `async_task(..., timeout=...)`, never
  globally, and never above `LLM_TASK_TIMEOUT_MAX`.
- Nesting: HTTP timeout × attempts < task timeout < `Q_CLUSTER["retry"]`, else a
  task is re-queued while still running (double execution, double cost).
- A job that times out sets a terminal error state on the existing status field.
- django-q raises `TimeoutException`, a `SystemExit` subclass that escapes
  `except Exception`.

## Skills

- Format: folder with `SKILL.md` (Agent Skills) plus `jeeves.yaml`. Agents: folder with
  `AGENT.md` plus `agent.yaml`, checked by `manage.py lint_agents` (ADR 0025). Skills are
  built by AI through the Jeeves MCP server and validated by one linter
  everywhere (`jeeves.skills.definition.lint`, `manage.py lint_skills`, CI).
  No dedicated skill editor UI. Run contract: ADR 0022.
- Provider and model are chosen in the skill. No LiteLLM for now.

## Tests and tooling

- PostgreSQL with pgvector only; SQLite is not a substitute.
- Dependencies come only from `uv.lock` (ADR 0115): CI and the image install with
  `uv sync --locked` and never resolve on their own. A change to the dependencies in
  `pyproject.toml` is committed together with its `uv lock`; supported Python versions are
  explicit in `requires-python`. How to update and roll back: `docs/dependencies.md`.
- Before every commit: `uv lock --check`, `ruff format .`, `ruff check .`, `lint-imports`,
  `python manage.py makemigrations --check --dry-run`, `python manage.py lint_skills`,
  `python manage.py lint_agents`, `python manage.py test`.
- Every change comes with tests. Contract tests for these rules are never removed.

## Maintenance rule

Whoever makes or changes a decision of this class updates this file (and adds an
ADR) **in the same PR**.
