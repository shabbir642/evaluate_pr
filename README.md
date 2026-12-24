# prboard

Automates the mundane half of PR review: find the PR, wait for checks, and —
only when every safety gate passes — approve and merge it. Risky PRs
(`master`/`prod`, sensitive files, big diffs, bots) are always left for you.

It has three layers you adopt in order:

- **Read-only board** (`prboard.py`) — shows a verdict per PR; takes no action.
- **Action mode** (`prboard.py --apply`) — approves/merges the safe ones.
- **Event-driven** (`prwatch.py`) — reacts the moment a PR is dropped in Slack
  mentioning you; no polling, nothing to launch.

The gate checklist is **config-driven** (`gate_rules` in `config.json`): add or
remove conditions by editing a list, no code changes.

## Repo layout

```
prboard/
  prboard.py                 engine: verdicts + approve/merge
  prwatch.py                 Slack Socket Mode listener (event trigger)
  config.example.json        copy to ~/.config/prboard/config.json and edit
  web/                       hosted dashboard (see below)
  deploy/
    run-prwatch.sh           launchd wrapper (loads secrets)
    com.vmock.prwatch.plist  launchd agent
    secrets.env.example       token template
  tests/                     test_verdicts / test_actions / test_rules
                             test_failsafe / test_trigger / test_window
                             test_progress / test_mergeability / test_notify
```

## Hosted dashboard

`web/` runs at https://evaluate-pr.vmock.fun. People sign in with GitHub, add their own classic token (`repo`
scope), and see the org's open PRs that wait for an approval they can give. They approve and merge there in their own
name, and only where GitHub lets them.

- Approving or merging reads the PR again first. It stops if there is a newer commit than the one on the page, or a
  warning (a failed check, a sensitive file, a big diff) that the person hasn't seen.
- Merges are merge commits. The dashboard never goes around a branch rule, not even for admins.
- People may approve their own code when another account raised the PR. The list and the history show it.
- The history (table `actions`) keeps who approved or merged what, and the warnings they went ahead with. People see
  only the repos their own token can open.
- Automatic approval (`web/automatic.py`) is on by default, merging included, for everyone who adds a token. The page
  says so and has a button to switch it off. PR links that are posted in the team's Slack channel are approved and
  merged in their name, under the rules shown next to the switches: into `uat`, every check green, none of the engine's
  gate rules, and not opened by them. Some of these everyone can change for themselves on the same page: which checks may
  fail, how big a PR may be, repos to leave out, PRs without checks, and merging PRs with sensitive files once people
  have approved them.
- Their own code in it is fine, as on GitHub. When a colleague opened the PR, an approval from the owner of the fork
  counts like any other. The owner is the last to be asked, and the history says when nobody else has approved it.
- Every link counts, whoever or whatever posts it: a person, an app or an AI assistant, in the channel or in a thread of
  the last day. Nothing else does, a review request for example. The bot says how it went in the thread under each link.
- That takes seconds. The channel is read every three seconds (threads once a minute, when someone has written there),
  and up to eight PRs are looked at at the same time. A PR
  waits 15 seconds after its last check, because one job of a workflow can be done before the next one starts; 50 when
  GitHub says that jobs are still to come. For PRs that wait for something, one small request asks about 50 of them.
- A PR is never with two threads at once, nothing is approved or merged twice, and merges into one repo take turns.
  When GitHub or Slack wants to be left alone, that token, or the channel, is.
- Tokens are stored encrypted. The key (`TOKEN_KEY`) exists only on the server, so the database alone opens none.
- A token is accepted only from the account that is signed in, and only if it opens the org's private repos.
- Signing in asks GitHub for no access. It only says who someone is.

```bash
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://... pytest tests/web     # creates and uses the schema evaluate_pr_test
```

Settings: `DATABASE_URL`, `TOKEN_KEY` (32 random bytes, base64url), `PUBLIC_URL`, `EVAL_ORG`, `GH_OAUTH_CLIENT_ID`,
`GH_OAUTH_CLIENT_SECRET`. A push to `master` tests and deploys it (`.github/workflows/deploy.yml`).

Automatic approval also needs `SLACK_BOT_TOKEN` (the bot from "Slack app setup" below, with `groups:history` for a
private channel or `channels:history` for a public one, `chat:write` for its replies, and invited to the channel),
`SLACK_CHANNEL` (the channel's id) and `SLACK_CHANNEL_NAME` (what the page calls it). It reads the channel instead of
waiting for events, so `prwatch.py` can run next to it with the same app. `IGNORED_CHECKS` (names or patterns,
separated by commas) are checks that may fail where the branch doesn't require them, for everyone who hasn't set their
own; the history says when one did.

Run the site as one process with many threads (`gunicorn --workers 1 --threads 48 web.app:app`). What it knows about
people and PRs is in its memory, and a second process would approve things a second time.

## Running tests

```bash
for t in tests/test_*.py; do python3 $t || break; done
```

No network or tokens needed — they run against a mocked GitHub (and, for
`test_trigger`, a stubbed `slack_sdk`, so no pip install either).

`test_failsafe` and `test_trigger` cover the degraded paths specifically: an
unreadable GitHub endpoint, a commit with no checks yet, a push landing between
gating and acting, a typo'd gate rule, and who is allowed to trigger a run.

## What it does

1. **Finds candidate PRs** from two feeds (union of both):
   - GitHub: open PRs where you're a requested reviewer or mentioned.
   - Slack (optional): scans `#cmc-deployments-team` for GitHub PR links —
     this catches the "someone just dropped the PR in the group" case that a
     formal review-request would miss.
2. **Evaluates each PR** against the safety checklist.
3. **Prints a verdict** per PR, worst-needs-you first, with reasons.

## Verdicts

| Verdict | Meaning |
|---|---|
| `READY → merge` | Approvals satisfied, checks green, no conflict. |
| `NEEDS YOU → review` | Green and waiting on your approval; nothing risky. |
| `MANUAL (red flag)` | Green but a red flag forces a human: `master`/`prod` base, sensitive paths, large diff, or bot/external author. |
| `CHANGES REQUESTED` | Someone requested changes. |
| `CONFLICT` | Merge conflict with base. |
| `CHECKS FAILED` | A required check failed. |
| `CHECKS PENDING` | Checks still running — wait. |
| `you approved, waiting` | You've approved; waiting on others. |
| `computing…` | GitHub hasn't finished computing mergeability; re-run shortly. |
| `skip (your PR)` | You authored it. |
| `draft/hold` | Draft or WIP/hold label. |

## The safety gates (what it checks)

- **`master` / `prod` → always MANUAL**, never flagged as auto-ready.
- Required checks green (uses branch protection's *required* checks when it can
  read them; otherwise all checks).
- No merge conflict (`mergeable` / `mergeable_state`).
- Required approval count (from branch protection) vs current approvals.
- No outstanding "changes requested".
- **Red flags force manual**: sensitive paths (`.github/workflows`, CI/CD,
  Dockerfiles, Terraform, DB migrations, secrets, dependency manifests/lockfiles,
  deploy/helm/k8s), oversized diff, bot or external author.

All thresholds and lists live in `config.json` — tune them to your repos.

## Setup

Requires Python 3.8+. No pip install (standard library only).

```bash
# 1. GitHub auth — easiest is to reuse your gh login:
export GITHUB_TOKEN=$(gh auth token)
# ...or a classic token with the repo scope. A fine-grained one can't read
#    check runs, so every PR would come out as MANUAL_REVIEW.

# 2. (optional) config
mkdir -p ~/.config/prboard
cp config.example.json ~/.config/prboard/config.json

# 3. (optional) Slack feed — a user token with channels:history / groups:history
export SLACK_TOKEN=xoxp-...
# channel id is prefilled to #cmc-deployments-team (C043639SVEY) in the config.

chmod +x prboard.py
```

## Usage

```bash
./prboard.py                 # GitHub review-requested + mentions feed
./prboard.py --slack         # also scan the Slack channel for PR links
./prboard.py --repo vmockinc/cmc-student-view     # one repo's open PRs
./prboard.py --pr https://github.com/vmockinc/cmc-student-view/pull/1017
./prboard.py --pr vmockinc/cmc-student-view#1017   # same thing, shorthand
./prboard.py --slack --json  # machine-readable, for piping
```

The read-only board shows both the `review-requested:` and `mentions:` feeds.
`--apply` uses **review-requested only** — being @-mentioned in a thread is a
question, not a request to merge. Pass `--include-mentions` to opt back in.

Discovery is limited to PRs **updated in the last 24 hours** (`updated:`, not
`created:` — a PR opened last week and pushed to an hour ago is still live).
Evaluating one PR costs ~6 GitHub calls, so this is the main lever on run time
once the feed is large. Change it with `discovery_window_hours` in config, or
per run:

```bash
./prboard.py --since-hours 72    # widen to three days
./prboard.py --since-hours 0     # no window at all
```

It never applies to an explicit `--pr`: if you name a PR, you get it.

### Acting on one named PR

`--pr` skips discovery entirely and works on just what you name — pair it with
`--apply` to act on a single PR:

```bash
./prboard.py --apply --dry-run --pr vmockinc/career-service-ui#833
```

Naming a PR this way **implies `--wait`**: if its checks are still running it
polls until they finish (up to `wait_timeout_seconds`, default 30 min) and then
acts. Without that, a run landing mid-CI prints `no action (CHECKS_PENDING)`
and nothing ever comes back for that PR. Pass `--no-wait` to get the old
one-shot behaviour.

Feed- and `--repo`-driven runs do **not** imply it — those can be dozens of
PRs, and the wait loop is sequential and costs ~6 API calls per poll, so one
stuck PR would block everything behind it. Use `--wait` explicitly there, or
let `prwatch` handle it: it waits on every PR, one thread each, in parallel.

It accepts a full URL (including `/files`, `#anchor` and `?query` suffixes), a
bare `github.com/owner/repo/pull/123`, another host for GitHub Enterprise, or
the `owner/repo#123` shorthand. The Slack scanner stays strict about full URLs
on purpose — it reads free-form messages, where loose matching would pick up
things that aren't PR links.

`--act-on-advisory` turns on `act_on_advisory_checks` for one run only, so you
can try it without changing stored config. `blocking_check_patterns` still
wins over it.

A run is mostly blocking network calls, so it draws a spinner on **stderr**
saying what it is waiting on — `[2/5] vmockinc/career-service-ui#786 —
evaluating…`. It turns itself off when stderr isn't a terminal, so pipes,
`--json`, launchd and CI logs stay clean; `--no-progress` forces it off.

## Notes & limitations

- **Branch protection** is read without admin rights: how many approvals and
  which checks a branch needs. If GitHub doesn't answer that, prboard falls back
  to `default_required_approvals` (1). The verdicts stay conservative (a PR is
  only `READY` when approvals and checks both pass).
- **Approvals count for the latest commit only.** After a push, someone has to
  approve again, even where GitHub itself would still accept the old approval.
- `mergeable` is computed asynchronously by GitHub; a brand-new PR may show
  `computing…` for a few seconds — just re-run.
- Rate limits: each PR costs ~5 API calls. The review-requested feed is usually
  a handful of PRs, so this is well within limits.

---

# Action mode (Phase 2) — approve + merge

The same engine can now *act*, not just report. It only ever acts on PRs whose
verdict is `NEEDS_YOUR_APPROVAL` / `READY_TO_MERGE` — anything `MANUAL` (master/
prod, sensitive paths, big diff, bot/external) is **never touched**. It
re-checks every gate at action time and pins the head commit, so a push that
lands mid-flight fails safely instead of merging new code.

```bash
# ALWAYS start here: shows what it WOULD do, changes nothing.
./prboard.py --apply --dry-run

# Live: approve the safe ones. Merging also requires enable_auto_merge in config.
./prboard.py --apply

# Wait for pending checks to finish, then act:
./prboard.py --apply --wait --pr https://github.com/vmockinc/cmc-student-view/pull/1017
```

Safety controls (in `config.json`):

- `enable_auto_merge` — **false by default.** With `--apply` it will *approve*
  but not *merge* until you set this true. Flip it on only once dry-runs look right.
- `merge_method` — `merge` (default) | `squash` | `rebase`.
- `enabled` — master kill switch; `false` = never act. Env `PRBOARD_DISABLE=1`
  does the same instantly.
- `audit_log` — every approve/merge is appended here with timestamp + SHA.
- `allow_no_checks` — **false by default.** A commit with no checks reported is
  treated as `CHECKS_PENDING`, not green; on a fresh push CI needs a moment to
  register. Set true only for repos that genuinely have no CI.

### Failed checks don't always block

A red check only blocks a merge when the base branch **requires** it. GitHub
applies branch protection when it computes `mergeable_state`, so prboard trusts
that rather than its own reading of the check list:

| `mergeable_state` | meaning | verdict |
| --- | --- | --- |
| `blocked` | a required check or review is unsatisfied | `CHECKS_FAILED` |
| `unstable` | mergeable; a **non-required** check is red | `CHECKS_ADVISORY` |
| `dirty` | merge conflict | `CONFLICT` |
| `clean` / `has_hooks` | green | proceeds |

`CHECKS_ADVISORY` means GitHub would let the merge through. The board names the
failing check in a `RED (ADVISORY)` column — which only appears when there is
something to put in it — and the action engine **ignores it** unless you set
`act_on_advisory_checks: true`.

Two globs, matched on the check's name, override that per check:

```json
"blocking_check_patterns": ["security-scan", "*e2e*"],
"advisory_check_patterns": ["guardrails", "*lint*"]
```

- `blocking_check_patterns` — never let this slide. Blocks even when GitHub
  says the check isn't required, and beats `act_on_advisory_checks`.
- `advisory_check_patterns` — known noise. Treated as advisory even when GitHub
  hasn't said the merge is unblocked. It only applies when **every** failing
  check matches, so one unexpected red check still blocks.

`blocking` wins over `advisory`. With neither set, the strict fallback is
unchanged.

Required checks and approvals are read from classic branch protection and from
repository rulesets (`/rules/branches/{branch}`); neither needs admin rights,
and the stricter one wins. If neither can be read, a red check keeps blocking —
the strict reading, not the permissive one.

Things that deliberately fail *closed* — each resolves to `MANUAL_REVIEW`, which
the action engine never touches:

- a GitHub endpoint the gates depend on (changed files, reviews, checks) can't be read,
  or only part of the checks could
- the changed-file list is truncated, so the path gates can't have seen everything
- a gate rule names a predicate that doesn't exist (run with `--json` to see it;
  startup also prints a warning, and `validate_gate_rules` lists every problem)

Approve and merge are pinned to the SHA the gates actually ran against, so a push
landing mid-run is rejected by GitHub rather than silently acted on.

---

# Event-driven (Phase 3) — `prwatch.py`

Instead of you running anything, `prwatch.py` reacts the moment a PR is dropped
in #cmc-deployments-team **and you're mentioned**. It then watches that one PR,
waits for its checks to go green, and runs the action engine. No polling.

It uses Slack **Socket Mode** (an outbound connection), so no public URL or
webhook is needed — it works from your Mac behind NAT. It only runs while your
Mac is awake and you're logged in; `launchd` keeps it alive and restarts it.

### Slack app setup (one time)

1. api.slack.com/apps → **Create New App** → From scratch → your VMock workspace.
2. **Socket Mode** → enable it. Generate an **App-Level Token** with scope
   `connections:write` → copy the `xapp-...` token.
3. **OAuth & Permissions** → add **Bot Token Scopes**: `groups:history` and
   `chat:write` (for the DM it sends you). Install to workspace → copy the
   `xoxb-...` bot token.
4. **Event Subscriptions** → enable → subscribe to the bot event
   `message.groups`.
5. **Invite the bot to the channel**: in #cmc-deployments-team, `/invite @YourApp`.

> `#cmc-deployments-team` (C043639SVEY) is a **private** channel, which is why
> the scope is `groups:history` and the event is `message.groups` — the
> `channels:*` equivalents are for public channels and would leave the bot
> connected but never triggered. For a public channel use `channels:history`
> and `message.channels` instead.

### macOS notifications

Each result that is worth your attention also posts a desktop banner — the same
condition that sends the Slack DM, so the two never drift.

It uses `terminal-notifier` when that is on `PATH`, which makes the banner
clickable (it opens the PR), and falls back to the built-in `osascript`
otherwise. No install is required; `brew install terminal-notifier` just
improves it.

```bash
PRBOARD_NOTIFY=0           # off
PRBOARD_NOTIFIER=osascript # force a backend: auto | terminal-notifier | osascript | off
```

Notifications are best-effort: they fire after an approve or merge has already
happened, so a failure is logged and ignored rather than reported as a failure
of the action. macOS asks permission the first time and shows nothing until it
is granted, Focus/Do Not Disturb suppresses banners, and it only works while
you are logged into the GUI session.

### Who can trigger it

A message starts a run when it is from a **human** (messages carrying
`bot_id`/`app_id` are ignored, so the GitHub or Jira Slack app posting a PR link
will not set anything off) in the configured channel, and contains a PR link,
and either:

- **you posted it** — no mention needed. The channel is for review and merge, so
  a link you drop there *is* the request, and you can queue one from your phone.
- **someone else posted it** and **@-mentioned you**, anywhere in the text.

Set `PRBOARD_ALLOWED_SENDERS` to a comma-separated list of Slack user ids to
narrow who else can trigger it. It never excludes you. Unset means any human in
the channel.

Edits are still ignored: a message edited to add the mention or the link does
not fire. Post a new message instead.

### Check the setup first

A misconfigured Socket Mode app does not error — it connects, authenticates,
logs `prwatch connecting` and then stays silent. `deploy/preflight.py` checks
each link separately so a failure names itself:

```bash
set -a; . ~/.config/prboard/secrets.env; set +a; .venv/bin/python3 deploy/preflight.py
```

It verifies both tokens are the right kind, that the bot authenticates, that it
holds `groups:history` and `chat:write`, that Socket Mode opens, and that GitHub
auth works — then prints what the process would do once triggered. It never
prints a token.

The channel-membership check needs `groups:read`, which **prwatch itself does
not use**. Without it you get a warning, not a failure — add the scope only if
you want that one check to run, otherwise just confirm by hand that the bot is
in the channel.

### Run it

A venv in the repo keeps the dependency somewhere launchd can reliably find it:

```bash
python3 -m venv .venv && .venv/bin/pip install slack_sdk
mkdir -p ~/.config/prboard
cp deploy/secrets.env.example ~/.config/prboard/secrets.env   # fill in tokens; chmod 600
chmod 600 ~/.config/prboard/secrets.env

# test in the foreground first (PRBOARD_DRY_RUN=1 is set in the example secrets):
export $(grep -v '^#' ~/.config/prboard/secrets.env | xargs) && ./prwatch.py
```

Drop a PR link mentioning yourself in the channel and watch the log. Once the
dry-run behaviour looks right, set `PRBOARD_DRY_RUN=0` (or comment the line
out) and set `enable_auto_merge: true` in config.

The startup line says exactly what the process will do, so check it before
walking away:

```
prwatch connecting — channel C043639SVEY, reacting to <@U02LS4K29KQ> from any human [DRY-RUN]
prwatch connecting — channel C043639SVEY, reacting to <@U02LS4K29KQ> from any human [LIVE, auto-merge ON, acting on PRs with non-required checks RED]
```

### Keep it running (launchd)

```bash
python3 deploy/install-launchd.py
```

It runs the preflight first and **refuses to install if it fails** — with
`KeepAlive` and `ThrottleInterval 30`, a broken agent restarts every 30 seconds
forever, which reads as "running" from the outside. Pass `--force` to override.

It fills in the plist's three `/Users/USERNAME` placeholders from where the repo
actually is, so there is nothing to hand-edit. `--channel C0XXXXXXX` sets
`PRBOARD_SLACK_CHANNEL` for the agent; without it the agent uses `slack_channel`
from your config.

```bash
python3 deploy/install-launchd.py --status      # loaded? pid? last exit code?
python3 deploy/install-launchd.py --uninstall   # stop and remove
```

Logs go to `~/Library/Logs/prwatch.out` and `.err`. Check `.err` first if the
agent seems to be running but nothing happens — a restart loop lands there.

The agent only runs while you are logged in and the Mac is awake; it is a
LaunchAgent, not a daemon.

`deploy/run-prwatch.sh` picks the interpreter itself: `$PRBOARD_PYTHON` if set,
otherwise `$PRBOARD_DIR/.venv/bin/python3`, otherwise the first `python3` on
PATH that can actually `import slack_sdk`. If none can, it exits with
instructions rather than letting launchd restart it every 30 seconds forever.
(launchd's PATH is minimal, so the wrapper also puts `/opt/homebrew/bin` and
`/usr/local/bin` back.)

## Recommended rollout

1. `./prboard.py` for a few days — confirm the verdicts match your judgment.
2. `./prboard.py --apply --dry-run` — confirm it would act on the right PRs.
3. `prwatch.py` in the foreground with `PRBOARD_DRY_RUN=1` — confirm the trigger fires.
4. Turn on `enable_auto_merge`, drop `PRBOARD_DRY_RUN`, install the launchd agent.

Don't skip to step 4. Each step is cheap and catches a different mistake.
