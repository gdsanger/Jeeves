# ADR 0134 · Track implementation of Jeeves improvements in GitHub

- Status: Proposed
- Refines: ADR 0105, ADR 0133

Once a J24 issue has been created, the development page follows the issue and the pull requests
the person explicitly associates with it. GitHub is where work is assigned, discussed, reviewed
and merged. Jeeves shows the current issue status, assignees and linked PRs beside their original
improvement. Draft, open, merged and closed without merge stay separate, including when several
PRs implement parts of the same issue.

The person supplies a PR number or canonical GitHub PR URL in the issue repository. A mention in a
comment or a similar title alone is insufficient to establish the connection. Links can be removed
without modifying GitHub. The worker verifies and fetches each PR from its base repository. The
GitHub links are built from the validated repository and numbers.

A separate bounded job backfills previously published improvements and polls the oldest due
records first. It reads two additional allow-listed [Issue](https://docs.github.com/en/rest/issues/issues#get-an-issue)
and [Pull Request](https://docs.github.com/en/rest/pulls/pulls#get-a-pull-request) REST endpoints.
Configure an existing enabled `github` read connection with the issue repository in `repos`
(or its owner wildcard), issue reads enabled and the token permitted to read Issues and Pull
requests. The existing `gh_issues` write connection is separate. Refreshes cannot send or
change data in GitHub.

Store metadata only. Show the previous state and its timestamp if refresh fails. Closed issues
and merged or closed PRs are polled less often. A GitHub merge is evidence about the code
change. Deployment and outcomes are tracked separately in later work.
