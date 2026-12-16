# stabilibot: agent instructions

Discord bot (discord.py) plus a small FastAPI app (`api/v1.py`, served by `cogs/api_server.py`) for the Stability OSRS clan. It is one of four repos that run as one system: `stabilibot`, `stabiliserver`, `stabilisite-backend`, `stabilisite` (all under `github.com/Fuzznip`).

## Branch and PR flow

- `staging` is the default branch. `main` is the release branch.
- Flow: task branch → pull request into `staging` → release pull request `staging` → `main`.
- Cut task branches from `origin/staging`, and open every pull request against `staging`. Use `origin/main` as the base only for a production hotfix.
- Open a `staging` → `main` release pull request only when asked for a release.
- Never commit to or push `staging` or `main` directly.
- Merging to `staging` deploys the Railway `staging` environment: the staging bot, running in the Discord test server against the staging backend. Merging to `main` deploys the production bot.

## What this repo owns

- Everything that talks to Discord as the bot: slash commands and cogs, roles, channels, nicknames, DMs, scheduled events.
- The HTTP API the backend calls to get those things done (`api/v1.py`). When the backend needs a new Discord operation, add the endpoint here and a thin wrapper in the backend's `helper/discord_helper.py`.
- It does not touch the database. Data comes from the backend over HTTP (`BACKEND_URL`, with `backend.BACKEND_HEADERS`).
- Roles and categories are looked up by name in the guild set by `GUILD_ID`, so the same code runs against the production server and the test server. Do not hardcode channel, role or guild IDs.

## Cross-repo changes

- When a change alters a contract (endpoint path, payload shape, auth, env var), find every consumer in the other repos and change them in the same task: one branch and one pull request per repo, same task name, each description linking the others and stating the merge order.
- The provider merges and deploys before the consumer. Prefer additive changes so each pull request is safe to deploy alone.
- New env vars go in `example.env` and are called out in the pull request, because they are set in Railway by hand, once for staging and once for production.

## Verification

- There is no full test suite. `.github/workflows/test-trial-board.yml` runs the trial board tests.
- At minimum, import-check the modules you changed, and say in your report what you could not run.
- Never commit `.env` files or secrets.
