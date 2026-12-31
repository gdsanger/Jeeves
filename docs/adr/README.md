# Architecture decision records

Decisions taken on 2026-12-12 while structuring the Jeeves core. German background documents live in the project's Outline collection.

| ADR | Title | Status |
|-----|-------|--------|
| [0001](0001-agent-runtime-mixed.md) | Agent runtime: mixed | Accepted |
| [0002](0002-background-jobs-with-django-q2-no-cron.md) | Background jobs with django-q2, no cron | Accepted |
| [0003](0003-single-user-actor-in-every-audit-entry.md) | Single user, actor in every audit entry | Accepted |
| [0004](0004-system-wide-urns.md) | System-wide URNs | Accepted |
| [0005](0005-business-applications-via-mcp-oauth-everywhere.md) | Business applications via MCP, OAuth everywhere | Accepted |
| [0006](0006-billing-api-for-jeeves-subscription-for-claude-code.md) | Billing: API for Jeeves, subscription for Claude Code | Accepted |
| [0007](0007-one-repository.md) | One repository | Accepted |
| [0008](0008-language-english-code-german-ui.md) | Language: English code, German UI | Accepted |
| [0009](0009-skills-agent-skills-format-plus-jeeves-metadata-built-by-ai.md) | Skills: Agent Skills format plus Jeeves metadata, built by AI | Accepted |
| [0010](0010-embeddings-bge-m3-on-pgvector.md) | Embeddings: BGE-M3 on pgvector | Accepted |
| [0011](0011-hosting-always-on-linux-box-no-local-models.md) | Hosting: always-on Linux box, no local models | Accepted |
| [0012](0012-contexts-instead-of-tenants.md) | Contexts instead of tenants | Accepted |
| [0013](0013-rules-as-data-ai-provider-chosen-in-the-skill.md) | Rules as data, AI provider chosen in the skill | Accepted |
| [0014](0014-files-in-the-shared-s3-of-kigis.md) | Files in the shared S3 of KiGis | Accepted |
| [0015](0015-app-django-htmx-pwa-as-a-dashboard.md) | App: Django + HTMX PWA as a dashboard | Accepted (chat provisional) |
| [0016](0016-ai-gateway-own-price-table-and-budget.md) | AI gateway with own price table and monthly budget | Accepted |
| [0017](0017-connection-secrets-encrypted-with-fernet.md) | Connection secrets encrypted with Fernet | Accepted |
| [0018](0018-tool-catalogue-blocked-until-classified.md) | Tool catalogue, blocked until classified, daily write limit | Accepted |
| [0019](0019-microsoft-365-read-only-delta-from-now.md) | Microsoft 365 read-only, delta sync "from now on" | Accepted |
| [0020](0020-django-6.md) | Django 6.1 | Accepted |
| [0021](0021-embeddings-via-ollama-on-the-linux-box.md) | Embeddings via Ollama on the Linux box | Accepted |
| [0022](0022-skill-runs-envelope-and-declared-actions.md) | Skill runs, result envelope and declared actions | Accepted |
| [0023](0023-rules-engine-and-approvals.md) | Rules engine and approvals | Accepted |
| [0024](0024-first-app-screens-inbox-studio-upload.md) | First app screens: inbox, studio raw view, upload with instruction | Accepted |
| [0025](0025-agents-step-loop-without-writing.md) | Agents: own step loop, one model call per job, no writing | Accepted |
| [0026](0026-orchestrator-tasks-events-schedules-emergency-stop.md) | Orchestrator: tasks, events, schedules, emergency stop, recovery | Accepted |
| [0027](0027-dashboard-quick-actions-and-upload-suggestions.md) | Dashboard, quick actions and upload suggestions | Accepted |
| [0028](0028-context-index-hybrid-search-and-file-text.md) | Context index, hybrid search and file text for skills | Accepted |
| [0029](0029-outline-as-first-context-source.md) | Outline as the first context source | Accepted |
| [0030](0030-memory-confirmed-facts-and-experience.md) | Memory: confirmed facts and experience from the audit log | Accepted |
| [0031](0031-docker-on-the-linux-box-deployed-after-merge.md) | Docker on the Linux box, deployed after every merge to main | Accepted |
| [0032](0032-oauth-client-for-mcp-connections.md) | OAuth client for MCP connections | Accepted |
| [0033](0033-jeeves-mcp-server-with-oauth-and-skill-drafts.md) | Jeeves MCP server with OAuth and skill drafts | Accepted |
| [0034](0034-central-mail-intake-and-mail-butler.md) | Central mail intake and the mail butler | Accepted |
| [0035](0035-outlook-categories-and-replies-as-allow-listed-m365-writes.md) | Outlook categories and replies as allow-listed Microsoft 365 writes | Accepted |
| [0036](0036-notices-from-business-applications.md) | Notices from business applications | Accepted |
| [0037](0037-bulk-tool-classification-in-the-app-with-suggestions.md) | Bulk tool classification in the app, with suggestions | Accepted |
| [0038](0038-reconcilers-record-agira-merges.md) | Reconcilers: Jeeves records merges in Agira's Agent Queue | Accepted |
| [0039](0039-error-reporting-with-sentry.md) | Error reporting with Sentry | Accepted |
| [0040](0040-sentry-errors-to-agira-issues.md) | Sentry errors become Agira issues through an analysis skill | Accepted |
| [0041](0041-readable-skill-results-and-discarding-sentry-errors.md) | Readable skill results, one entry per Sentry error, discarding noise | Accepted |
| [0042](0042-todos-live-in-jeeves.md) | Todos live in Jeeves: capture, qualify, do or hand over | Accepted |
| [0043](0043-trash-unwanted-mail-and-master-categories.md) | Moving unwanted mail to Deleted Items, and Jeeves' master categories | Accepted |
| [0044](0044-database-backup-by-the-worker-to-s3.md) | Database backup by the worker, age-encrypted, to S3 | Accepted |
| [0045](0045-degree-of-autonomy-on-the-dashboard.md) | Degree of autonomy on the dashboard | Accepted |
| [0046](0046-kigis-tile-open-invoices-and-tasks.md) | KiGis tile with open invoices and KiGis tasks | Accepted |
| [0047](0047-reading-images-and-scans-with-vision.md) | Reading images and scans with vision | Accepted |
| [0048](0048-receipts-become-expense-claims-in-moneyplan.md) | Receipts become expense claims in MoneyPlan | Accepted |
| [0049](0049-calendar-appointments-today-and-tomorrow.md) | Calendar appointments under "Heute & morgen" | Accepted |
| [0050](0050-no-duplicate-or-low-value-facts.md) | No duplicate or low-value facts in memory | Accepted |
| [0051](0051-closing-unclear-proposals.md) | Closing unclear proposals, one entry per agent case | Accepted |
| [0052](0052-uploaded-invoices-to-kigis.md) | Uploaded invoices go to KiGis; an upload can be handed on | Accepted |
| [0053](0053-agira-tile.md) | Agira tile with running jobs, open issues and recently closed ones | Accepted |
| [0054](0054-kigis-invoice-drafts-need-you.md) | KiGis invoice drafts under "Braucht dich" | Accepted |
| [0055](0055-todo-follow-up-and-reminder-drafts.md) | Follow-up dates and reminder drafts for todos | Accepted |
| [0056](0056-search-and-act-on-context-sources.md) | Search the context and act on one source | Accepted |
| [0057](0057-support-cases-with-read-only-code-research.md) | Support cases, worked out with context and a read-only code research | Accepted |
| [0058](0058-send-kigis-invoice-drafts-after-approval.md) | Preview a KiGis invoice draft and send it after approval | Accepted |
| [0059](0059-kigis-cover-letter-edited-on-the-proposal.md) | The KiGis cover letter is written by KiGis and edited on the proposal | Accepted |
| [0060](0060-correct-a-wrongly-sorted-mail.md) | A wrongly sorted mail can be corrected, and the correction is remembered | Accepted |
| [0061](0061-archive-private-uploads.md) | Private uploads are archived in Jeeves | Accepted |
| [0062](0062-info-mails-to-look-over-and-tick-off.md) | Mails sorted as information are listed to look over and tick off | Accepted |
| [0063](0063-skills-switched-off-per-instance.md) | Skills can be switched off per instance | Accepted |
| [0064](0064-search-relevance-per-hit.md) | The search page shows a relevance per hit | Accepted |
| [0065](0065-matters-hold-what-belongs-to-one-topic.md) | Matters hold what belongs to one topic | Accepted |
| [0066](0066-spreadsheets-in-the-context.md) | Spreadsheets are read into the context by code | Accepted |
| [0067](0067-skills-offered-to-fit-the-element.md) | Jeeves offers the skills that fit an element, words are optional | Accepted |
| [0068](0068-skills-written-in-the-studio.md) | Skills are written in the Studio, in a conversation with Jeeves | Accepted |
| [0069](0069-requests-become-jeeves-todos.md) | Requests become Jeeves todos, not KiGis tasks; the triage keeps newsletters to advertising | Accepted |
| [0070](0070-second-instance-pulls-the-proven-revision.md) | A second instance pulls the revision the primary instance runs | Accepted |
| [0080](0080-morning-briefing-built-by-code-mailed-to-christian.md) | The morning briefing is built by code and mailed to Christian without approval | Proposed |
| [0088](0088-research-background.md) | A web research can be given background from Christian's world | Proposed |
| [0087](0087-web-research.md) | Web research with search, page reading and a research agent | Proposed |
| [0089](0089-office-documents-in-the-brand-of-a-context.md) | Office documents in the brand of a context | Proposed |
| [0090](0090-letters-and-uploads-as-word.md) | Letters and uploads as Word in the sender's brand | Proposed |
| [0099](0099-context-labels-set-by-a-person.md) | A person sets a source's context labels, and they stay | Accepted |
| [0098](0098-files-attached-to-a-mail-before-approval.md) | Files are attached to a mail before approval, by a person | Proposed |
| [0114](0114-budget-reservations.md) | Budget reservations: parallel calls cannot spend the same remaining budget | Proposed |
| [0115](0115-reproducible-installations-with-uv-lock.md) | Reproducible installations from one uv lock | Proposed |
| [0113](0113-source-freshness.md) | Every watch and calendar records its reads; tiles and briefing show how fresh each one is | Proposed |
| [0116](0116-decisions-by-skill-version.md) | Decisions are measured per proposal and skill version | Proposed |
| [0117](0117-contribution-report.md) | The control room shows what Jeeves contributes, per skill version | Proposed |
| [0118](0118-rule-changes-are-simulated-before-activation.md) | Rule changes can be simulated on stored runs before they are activated | Proposed |
| [0119](0119-promises-tracked-by-hand.md) | Promises are tracked by hand first | Proposed |
| [0120](0120-candidate-promises-from-mail.md) | Candidate promises are suggested from mail, only on a click | Proposed |
| [0121](0121-day-plan-from-real-availability.md) | The day plan is built by code from real availability | Proposed |
| [0139](0139-a-missing-rule-is-never-folded.md) | A missing rule target is never folded away | Proposed |
| [0137](0137-a-found-capability-is-never-a-dead-end.md) | A found capability is never a dead end | Proposed |
| [0136](0136-check-capabilities-from-unclear-proposals.md) | Check a capability from an unclear proposal | Proposed |
| [0135](0135-start-improvement-agents-in-github-actions.md) | Start improvement agents in GitHub Actions, one approval per stage | Proposed |
| [0134](0134-track-improvement-implementation-in-github.md) | Track implementation of Jeeves improvements in GitHub | Proposed |
| [0133](0133-publish-approved-improvements-as-github-issues.md) | Publish approved improvements as GitHub issues | Proposed |
| [0132](0132-review-improvements-from-confirmed-gaps.md) | Review improvement proposals from confirmed gaps | Proposed |
| [0131](0131-assess-confirmed-capability-gaps.md) | Assess confirmed capability gaps | Proposed |
| [0130](0130-collect-confirmed-capability-observations.md) | Collect confirmed capability observations | Proposed |
| [0129](0129-check-capabilities-on-case-material.md) | Check a capability in a case or matter | Proposed |
| [0128](0128-capability-catalogue.md) | Machine-readable product capabilities | Proposed |
| [0127](0127-repeated-choices-become-reversible-rule-suggestions.md) | Repeated, consistent decisions become reversible rule suggestions | Proposed |
| [0126](0126-weekly-business-review-from-stored-data.md) | The weekly business review is computed by code from stored data, at the week's end | Proposed |
| [0125](0125-people-organizations-and-projects.md) | People, organizations and projects are connected by stable ids, within one context | Proposed |
| [0124](0124-quick-capture-on-a-phone.md) | Quick capture on a phone goes through one entry and the existing flows | Proposed |
| [0123](0123-meetings-prepared-from-linked-sources.md) | Meetings are prepared from linked sources, notes become follow-ups by a click | Proposed |
| [0122](0122-home-page-as-daily-workspace.md) | The home page is a daily workspace | Proposed |
| [0112](0112-invoice-totals-per-currency.md) | Open invoice totals per currency, never added across currencies | Proposed |
| [0111](0111-long-pages-and-texts-to-copy.md) | Long web pages reach prompts as excerpts; the case worker drafts texts to copy | Proposed |
| [0110](0110-new-case-without-a-subject.md) | Christian starts a case himself ("Neuer Fall"), with instruction, files and labels | Proposed |
| [0109](0109-case-worker-searches-the-web.md) | The case worker searches the web through research rounds; pages never reach it | Proposed |
| [0108](0108-writing-from-a-matter.md) | Mails and letters are written right on a matter; a mail is sent after approval | Proposed |
| [0107](0107-house-updates-and-energy-gaps.md) | House updates wait on the board; missing energy months are filled in | Proposed |
| [0106](0106-github-issues-as-second-issue-target.md) | GitHub issues as a second issue target | Proposed |
| [0105](0105-github-wiki-and-issues-as-context.md) | GitHub wiki pages and issues as context sources | Proposed |
| [0104](0104-case-worker-works-a-todo.md) | The case worker works a todo to its end; a mail goes only to the recipient the person picks | Proposed |
| [0103](0103-conversations-on-a-matter.md) | A conversation on a matter is analysed; its points are taken over by a click | Proposed |
| [0102](0102-case-worker-reads-with-tools.md) | The case worker looks things up with reading tools and the code research | Proposed |
| [0101](0101-case-worker-works-unclear-cases-to-a-solution.md) | A case worker works unclear cases to a solution (stage S0) | Proposed |
| [0100](0100-home-assistant-read-only.md) | Home Assistant is read only: house problems and a monthly energy report | Proposed |
| [0097](0097-support-case-follows-its-agira-issue.md) | A support case follows its Agira issue | Accepted |
| [0096](0096-html-signatures.md) | A mailbox signature may be HTML | Accepted |
| [0095](0095-global-search.md) | One global search over every area, questions searched by what they are about | Accepted |
| [0094](0094-upload-offers-judge-the-content.md) | Upload offers judge the content and include the matters a file may belong to | Accepted |
| [0093](0093-sentry-analysis-taken-over-as-support-case.md) | A Sentry analysis can be taken over as a support case, with code research | Accepted |
| [0092](0092-mail-attachments-travel-with-the-mail.md) | A mail's attachments travel with the mail to every skill | Accepted |
| [0086](0086-support-rules-maintained-in-the-app.md) | Support rules are maintained in the app, picked from Agira | Proposed |
| [0085](0085-code-research-delivers-its-answer-and-explains-itself.md) | The code research delivers its answer and explains a session without one | Proposed |
| [0084](0084-files-and-agira-project-on-a-matter.md) | Files are uploaded on a matter; a matter names its Agira project | Proposed |
| [0083](0083-code-research-digs-deeper.md) | The code research digs deeper and reports hypotheses, steps and a workaround | Proposed |
| [0091](0091-silent-notice-watches-and-a-hard-deadline-for-code-research.md) | Silent notice watches are reported; code research has a hard deadline | Proposed |
| [0081](0081-jeeves-reports-its-own-health.md) | Jeeves reports its own health | Proposed |
| [0082](0082-push-notifications-to-the-persons-devices.md) | Push notifications to the person's devices, only for what matters | Proposed |
| [0079](0079-follow-up-on-sent-mail-without-an-answer.md) | Sent mail without an answer is followed up, by code, with one approved reminder | Proposed |
| [0078](0078-working-in-the-support-area.md) | Working in the support area: cases without a source, follow-ups, answer as mail | Proposed |
| [0076](0076-new-mails-suggested-to-matters-by-topic.md) | New mails are suggested to matters by topic; the dashboard shows what is new on matters | Proposed |
| [0075](0075-ways-forward-from-an-unclear-proposal.md) | Ways forward from an unclear proposal | Proposed |
| [0074](0074-mail-from-the-chat-sent-through-jeeves.md) | Mail from the chat is sent through Jeeves, from the right mailbox, after approval | Accepted |
| [0077](0077-quick-actions-and-new-mail-in-the-app.md) | The quick actions tile offers fixed shortcuts; a new mail can be written in the app | Proposed |
| [0073](0073-mail-bodies-edited-as-html-before-approval.md) | Mail bodies are edited as HTML before approval; a refused proposal can be proposed again | Accepted |
| [0072](0072-advertising-spam-and-routine-notices-stay-out-of-the-context.md) | Advertising, spam and routine notices stay out of the context | Accepted |
| [0071](0071-mail-files-in-the-context.md) | Uploaded mail files (.eml, .msg) are read into the context by code | Accepted |
| [0138](0138-roadmap-reconciliation-from-development-evidence.md) | The roadmap evidence table is reconciled from explicit mappings and verified evidence, as a reviewed patch | Accepted |
| [0139](0139-one-click-implements-an-improvement-as-a-draft-pr.md) | One click implements an improvement as a draft pull request | Accepted |
| [0140](0140-analysis-closes-handled-sentry-errors-locally.md) | The Sentry analysis closes handled user errors locally as "nothing to do" | Accepted |
| [0141](0141-a-refused-model-call-keeps-the-providers-explanation.md) | A refused model call keeps the provider's explanation | Accepted |
| [0142](0142-social-posts-from-the-website-through-buffer.md) | Social posts from the own website, published through Buffer after approval | Proposed |
| [0143](0143-website-visits-from-umami-in-the-weekly-review.md) | Visits of the own website come from Umami into the weekly review, read only | Proposed |
| [0144](0144-a-skill-the-person-picks-is-carried-out.md) | A skill the person picks for a file is carried out, not questioned | Proposed |
| [0145](0145-one-archive-for-every-document.md) | One archive for every document, and it never refuses | Proposed |
| [0146](0146-chat-in-the-app-that-acts.md) | A chat in the app that acts, with approval tiles | Proposed |
| [0147](0147-dated-notes-and-document-dates-on-a-matter.md) | Dated notes on a matter; files stand at the date of their document | Proposed |
