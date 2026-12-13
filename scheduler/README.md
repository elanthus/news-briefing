# Scheduler

A Cloudflare Worker that starts the daily briefing and its watchdog with `workflow_dispatch`.
GitHub's `schedule:` trigger started the daily run 8 to 17 hours late, and that late run replaced the on-time briefing.
A dispatch starts within seconds.
The daily workflow has no `schedule:` trigger of its own, so this Worker is the only thing that starts it on time.

The Worker only starts runs.
`briefing_watchdog.py` still decides whether a missed date needs a recovery run.
Each hourly check also opens an issue when a fallback-chain model or the review repair keeps failing, or when OpenRouter stops listing a model the briefing uses or lists an expiration date for it.
The [publication contract](../docs/publication-archive-contract.md#missed-run-watchdog) lists those rules and their limits.

The daily dispatch does not check whether today is already recorded.
It is a `single-day` run, so it regenerates today and replaces an existing successful report for that date.
The [publication contract](../docs/publication-archive-contract.md#scheduling-and-corpus-windows) defines that rule.

| Cron (UTC) | Workflow | Inputs |
|---|---|---|
| `30 13 * * *` | `daily-briefing.yml` | `mode: single-day` |
| `41 * * * *` | `daily-briefing-watchdog.yml` | `dry_run: false` |

## Token

The Worker needs a GitHub fine-grained personal access token in the `GITHUB_TOKEN` secret.

- Repository access: only `news-briefing`.
- Permissions: Actions, read and write. Nothing else.

Anyone holding the token can start and cancel workflow runs, and each daily run spends model credits.
It cannot read secrets or push code.

When the token expires, dispatches fail with HTTP 401 and the Worker logs show the failure.
No daily run starts, and the Worker's hourly watchdog dispatch stops too.
The first automatic recovery is then the watchdog's own GitHub-scheduled check after 10:30 Eastern.
GitHub has been running that hourly cron only about every eight hours, so neither recovery below is certain.
A watchdog check starts a late run for a missed date only before 23:15 Eastern, and only while fewer than three dispatched runs have tried that date.
When no run for the date exists, the check also waits until 10:30 Eastern.
The Worker's daily dispatch counts as one of the three, so the watchdog can start at most two more.
After a run finished without recording the date, it waits only twenty minutes.
After a run has had no job for an hour, it does not wait: it treats that run as stuck, cancels it, and starts a new one.
A check at or after 23:15 Eastern, or after three dispatched runs, opens an issue instead of starting a run.
That check opens no issue while a daily run is unfinished and not stuck, or while a run for the date finished less than twenty minutes ago.
A later check on the same date decides again.
A check on the next Eastern date opens an issue for the missed date only if the ledger has a row for an earlier date.
It opens no issue while a run for the missed date is unfinished and not stuck, or finished less than twenty minutes ago.
Later checks on that next date decide again.
Checks on dates after it do not examine the missed date, so if such a run holds back every check on the next date, no issue is opened.
If no check runs in that time, nothing reports the missed date.
Renew the token before it expires and store the new value with the `secret put` command below.

## Deploy

Run these commands from this directory.
`wrangler.toml` names the Worker, so commands run elsewhere fail with "required worker name is missing".

```bash
cd scheduler
```

```bash
npm test
```

```bash
npx wrangler@4.167.0 deploy
```

```bash
npx wrangler@4.167.0 secret put GITHUB_TOKEN
```

`secret put` prompts for the value, so the token never appears in shell history.

## Check that it works

The Cloudflare dashboard lists each cron invocation under Workers & Pages → `news-briefing-scheduler` → Logs.
A successful dispatch logs `dispatched <workflow> (HTTP 204 …)`, and the run appears in the repository's Actions tab within seconds.

To test without waiting for the cron, run the Worker locally against GitHub.
This starts a real run.

```bash
npx wrangler@4.167.0 dev --test-scheduled
```

The request below dispatches the watchdog.
When today's date is already recorded, the watchdog starts no run.
It can still open an issue for yesterday if the ledger has rows for earlier dates and none for that date.

Request `http://localhost:8787/__scheduled?cron=41+*+*+*+*`.
Local dev reads the token from `scheduler/.dev.vars`, which is ignored by git.
