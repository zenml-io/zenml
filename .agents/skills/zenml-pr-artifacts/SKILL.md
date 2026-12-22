---
name: zenml-pr-artifacts
description: Publish or update reviewer-focused Markdown or HTML artifacts on a ZenML pull request's Artifacts tab. Use before requesting review on non-trivial PRs (cross-cutting CLI/client/server/model/migration changes, orchestrator or step-operator lifecycle shifts, integration architecture changes, webhook or auth flows, or live-stack verification results), or when asked to attach a walkthrough, visual comparison, or verification report to a PR.
---

# Publish pull request artifacts

Attach reviewer-focused evidence to a pull request's **Artifacts** tab on GitHub when a flat diff hides the real structure or proof of work. This step is optional and additive: keep the PR description self-contained (including `## Upgrade impact` when relevant), because GitHub Pull Request Artifacts is a per-user Feature Preview opt-in (`Profile → Feature preview → Pull Request Artifacts`) and reviewers who have not enabled it will not see the tab.

## When to attach (and when to skip)

- Attach an artifact when the PR spans multiple layers (CLI, client, server, models, schemas, migrations, or docs), changes orchestrator, step-operator, scheduling, or webhook lifecycles, introduces or refactors an integration architecture, or carries live-stack verification output, benchmarks, or visual comparisons that read much better outside a diff.
- Skip for small bug fixes, dependency bumps, doc tweaks, and any change whose diff already reads clearly in one pass.

## Rules

- **Confirm with the user before publishing** unless they already asked you to attach a PR artifact. Publishing writes shared content to the PR immediately (there is no dry-run mode), and reviewers may see it even if the author has not enabled the Feature Preview tab.
- **Open a Draft PR first when preparing pre-review artifacts.** GitHub attaches artifacts to an existing PR number, so create the PR with `gh pr create --draft --base develop`, publish and verify the artifact, then mark the PR ready with `gh pr ready`.
- **Lead with structure and evidence, not diff narration.** Cover what changed structurally, why this shape was chosen, backward-compatibility or upgrade trade-offs, the best order to read the diff, and observed test or live-stack verification results.
- **Keep secrets and credentials out of artifacts.** Never include API keys, ZenML tokens, cloud credentials, or private store URLs in an artifact.
- **Reuse a stable artifact name** (such as `walkthrough`, `architecture`, `verification`, or `visual-diff`). Publishing under an existing name overwrites your own artifact in place with a new version instead of piling up duplicates. Names must start and end with a letter or number, may contain letters, numbers, spaces, `.`, `-`, and `_`, and must not be all digits.
- **Keep the artifact type consistent per name.** Use `generic` for Markdown (supports Mermaid diagrams, tables, and `--attach` screenshots or videos via `gh pr-artifact`) and `embedded_html` for self-contained interactive HTML (inline CSS/JS with no external network dependencies). GitHub refuses changing an existing artifact's type under the same name, and attachments only work on `generic` Markdown.
- **Understand commit association (`commit_oid`).** GitHub's default artifact view only shows artifacts bound to the current head commit plus unassociated ones, so a commit-bound artifact drops out of the default view after any new push. Bind evidence like verification or benchmarks to the current head commit (the `gh pr-artifact publish` default) and re-publish after pushing new commits, or pass `--commit ''` (omit `commit_oid` in `gh api`) for PR-wide walkthroughs that should stay visible across minor fixups.
- **Keep scratch files out of git.** Write temporary Markdown or HTML files to `/tmp` (or another untracked scratch path) before publishing, and do not commit them.

## 1. Inspect the PR and existing artifacts

Confirm the PR number and head commit SHA, then list existing artifacts so you reuse names intentionally.

```bash
gh pr view --json number,url,headRefOid
gh api "repos/zenml-io/zenml/pulls/<pr>/artifacts?commit_oid=all" --jq '.[] | {number, name, type, commit_oid}'
```

If `gh-pr-artifact` is installed, `gh pr-artifact list <pr> --repo zenml-io/zenml --commit all` shows the newest retained version of each artifact across commits.

## 2. Draft the artifact locally

Write the complete Markdown or self-contained HTML document to a temporary file (for example `/tmp/pr-<pr>-walkthrough.md` or `/tmp/pr-<pr>-walkthrough.html`). For Markdown artifacts with local screenshots or recordings, reference each local file with the same path you pass to `--attach` in step 3 (for example `![After](./screenshots/after.png)`).

## 3. Publish the artifact

Check whether the official `gh-pr-artifact` extension is installed (`gh pr-artifact --help`). Prefer `gh pr-artifact` when available—and install it (`gh extension install github/gh-pr-artifact`) if you need `--attach` for local images or videos. Otherwise fall back to `gh api`, which works out of the box with existing `gh` authentication.

With `gh pr-artifact` (`publish` binds to the PR head commit automatically):

```bash
# Markdown report (repeat --attach for local images or videos referenced in the Markdown)
gh pr-artifact publish <pr> --repo zenml-io/zenml \
  --name walkthrough \
  --body-file /tmp/pr-<pr>-walkthrough.md \
  --attach ./screenshots/before.png \
  --attach ./screenshots/after.png

# Self-contained HTML report
gh pr-artifact publish <pr> --repo zenml-io/zenml \
  --name walkthrough \
  --type embedded_html \
  --body-file /tmp/pr-<pr>-walkthrough.html
```

Without `gh pr-artifact` (`gh api` fallback for Markdown or self-contained HTML without local media attachments):

```bash
head_sha=$(gh pr view <pr> --repo zenml-io/zenml --json headRefOid --jq .headRefOid)
python3 -c 'import json, pathlib, sys; print(json.dumps({"type": sys.argv[1], "body": pathlib.Path(sys.argv[2]).read_text(), "commit_oid": sys.argv[3]}))' \
  generic /tmp/pr-<pr>-walkthrough.md "$head_sha" \
| gh api --method PUT "repos/zenml-io/zenml/pulls/<pr>/artifacts/walkthrough" --input -
```

Pass `embedded_html` instead of `generic` when uploading an HTML file. URL-encode spaces in the artifact name if the name contains spaces, or use hyphenated names like `visual-diff`.

## 4. Verify and share

Confirm the command succeeded (`created` or `updated` from `gh pr-artifact`, or HTTP 200/201 JSON containing `number` from `gh api`), then verify the artifact appears in the PR's list (with the expected `commit_oid` when commit-bound).

GitHub's REST API does not return the artifact's web URL; construct it from the returned artifact `number`:

```text
https://github.com/zenml-io/zenml/pull/<pr>/artifacts/<number>
```

If you opened a draft PR to inspect the artifact first, mark it ready with `gh pr ready <pr>` once it looks right. Optionally add a short note in the PR description pointing reviewers to the Artifacts tab.

## 5. Update or delete later

- **Update after review commits:** re-run step 3 with the same artifact name and type after pushing new commits.
- **Delete an obsolete artifact:** deletion cannot be undone, so confirm with the human before running `gh pr-artifact delete <pr> <number-or-name> --repo zenml-io/zenml --yes` or `gh api --method DELETE "repos/zenml-io/zenml/pulls/<pr>/artifacts/<number-or-name>"`.
