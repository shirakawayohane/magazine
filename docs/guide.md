# User guide

[Back to magazine](../README.md)

## Installation and updates

Python 3.10+ and Git are prerequisites. The installer does not install either provider CLI.
The release instructions in the README pin the source to a tag. Keep that clone in place:
the installed command points to it. Moving or deleting the clone breaks that command.

For the current development version instead of a tagged release:

```sh
git clone https://github.com/shirakawayohane/magazine.git
cd magazine
./install.sh
```

On Windows, run `powershell -ExecutionPolicy Bypass -File windows\install.ps1` in the clone.

The optional remote installers fetch the development branch, not a pinned release:

```sh
curl -fsSL https://raw.githubusercontent.com/shirakawayohane/magazine/main/install.sh | bash
```

```powershell
irm https://raw.githubusercontent.com/shirakawayohane/magazine/main/windows/install.ps1 | iex
```

The remote installation stores the source in the user's `.local/share/magazine`
directory. `MAGAZINE_SRC` overrides that destination for remote installation.
On macOS/Linux the command is a symlink at `.local/bin/mag`; Windows gets `.local/bin/mag.cmd`.

When piped into Bash, the installer skips optional shell integration and background
monitoring. Run the local installer interactively to enable those options. Windows
prints a separate command for installing its Scheduled Task; it does not enable it automatically.

To update a development clone, use `git pull --ff-only` and run its installer again.
For a release clone, fetch tags and check out the release you want before reinstalling.
Restart an existing monitor after an update so it loads the new code.

Once a day, the first `mag` command you run asks GitHub in the background whether a
newer release exists (nothing else is sent). The next command in a terminal then
prints the update command once a day. Set `"update_check": false` in `config.json`, or
`MAGAZINE_NO_UPDATE_CHECK=1`, to turn this off.

## Codex setup

Magazine uses the file-based Codex credential store and session directory under
`CODEX_HOME` (default: `.codex` in the user's home directory). It does not implement
keyring-only authentication or API-key account rotation.

OpenAI supports several [credential storage modes](https://learn.chatgpt.com/docs/auth#credential-storage).
If your environment permits file storage, select this in your Codex configuration before
using `codex login` and `mag add codex-main --provider codex`:

```toml
cli_auth_credentials_store = "file"
```

Do not override an organization's authentication requirements. If you need keyring-only
storage or a managed login that does not expose this file, this magazine release is not
compatible with that setup.

Running Codex processes can retain the old login even after the credential file
changes. Magazine now applies account changes to the shared server without
restarting it or reopening conversations:

```sh
mag use codex-main
```

The command starts a background authentication monitor and returns without waiting
for ongoing work. `mag next --provider codex`, `mag auto`, and `mag watch` use the
same path. Selecting the current alias again repairs a stopped monitor. Further
selections replace the saved login; the monitor always applies the latest file.
The monitor waits for loaded conversations to finish, including turns awaiting
approval, before applying a different login. Account handover can change Codex's
application network permissions, so it is not applied in the middle of active work.
While waiting, renewal requests for the older running account use its existing
vault slot without overwriting the newly selected file. Failed turns can be repaired
without reopening the conversation.

The idle check and handover are not atomic: a new turn starting immediately between
them can still be affected by Codex's permission update. This does not guarantee
uninterrupted inference. Detached background commands are not represented by the
conversation-status check.

**Keep the authentication monitor running.** Codex's external-token mode makes
magazine responsible for renewal. The monitor renews tokens five minutes before
expiry, handles Codex's renewal requests, saves rotated credentials in the normal
file and account vault, and reconnects after connection loss. The monitor is
separate from `mag watch`; disabling usage-based rotation does not stop token renewal.

`mag status` reports pending application, active monitoring, reconnection, or a
renewal problem. If the monitor has stopped or you reboot, run `mag use codex-main`
again. Temporary renewal failures are retried. If credentials have been revoked,
run `mag login codex codex-main`, then `mag use codex-main`. Stopping the monitor
while the shared server remains in external-token mode can cause authentication
errors once its current access token expires.

This integration uses Codex's experimental `chatgptAuthTokens` protocol over its
Unix control socket and was tested with Codex **0.162.1** on macOS. Compatible Unix
shared servers are required. If no socket exists, magazine does not start one;
new sessions use the saved file normally. Separate standalone, IDE, and Desktop
servers are not updated and may still require their own restart. Older Codex
versions and Windows live handover have not been verified. Magazine does not
fall back to automatically restarting an unsupported server.

## Antigravity CLI setup

Magazine supports the Antigravity CLI (`agy`) on macOS. `agy` keeps its Google
sign-in in the login keychain (service `gemini`, account `antigravity`); magazine
reads and replaces that item with the same `security` tool `agy` uses, so no keychain
prompt appears. API-key (`GEMINI_API_KEY`) and Application Default Credentials
sign-ins are not managed.

```sh
agy                                   # sign in inside agy if you have not yet
mag add agy --provider antigravity    # save the account agy is signed in to
mag limits                            # Gemini and Claude/GPT windows
mag use agy                           # switch agy to this account
```

**Usage.** Magazine runs `agy -p /usage --output-format json`, which answers from
the account quota without starting an agent turn or spending quota. It takes a few
seconds, so a reading is reused for a minute. Only the account `agy` is signed in
to can be measured; other Antigravity accounts show the last reading taken while
they were in use. Magazine never starts `agy` when no sign-in is stored, and it
starts it with browser opening disabled, so a status check cannot open a Google
sign-in page.

**Switching.** `mag use`, `mag next --provider antigravity`, and `mag watch` replace
the keychain item. An `agy` session that is already open keeps the sign-in it
started with; start `agy` again to use the new account. If you sign in again inside
`agy`, magazine notices the new sign-in and updates the stored copy for that account.

**Automatic switching.** `mag watch` reads Antigravity usage at the same interval as
the Claude usage check (`--api-interval`, five minutes by default). It looks only at
the quota group that contains the model selected in `agy`'s settings, because
Gemini and Claude/GPT groups are counted separately.

**Signing in to another account (experimental).** `mag login antigravity ALIAS`
starts `agy` with a throwaway home directory and tells it that it is running over
SSH, so `agy` stores the new sign-in in a file there instead of the keychain. Sign in,
quit `agy`, and magazine registers the account and deletes the throwaway directory.
The file layout is not documented by `agy`; if magazine cannot find the sign-in, it
says so and registers nothing.

A main account and the usage relay are not available for Antigravity.

## Account management

`mag add <name>` saves the currently signed-in Claude account. Add `--provider codex`
for Codex. Names are unique across providers; use names such as `main`, `spare`, and
`codex-main`.

`mag login claude spare` or `mag login codex codex-spare` runs the provider's login in
a temporary profile and saves the result. An existing name can refresh that same
account; it cannot be reassigned to a different account. Registration does not switch
the active login. `mag use <name>` performs the switch.

`mag next` rotates Claude accounts in registration order. `mag next --provider codex`
does the same for Codex. It skips accounts in recorded cooldown; Claude usage checks
can also exclude unavailable or exhausted candidates. Unknown usage is not proof
that an account is exhausted.

If credentials expire, sign in again through `mag login <provider> <name>`, or sign in
with the provider CLI and run `mag update <name>`. magazine refuses to overwrite an
account when the verified identity does not match.

`mag remove <name>` removes the saved account and its stored credentials. It does not
log the provider CLI out of an already active session.

### Main account

Some work stays with the account that created it — Claude Code Artifacts, for example,
are owned by the account that was signed in when they were published. Rotating through
spares scatters that work. Mark the account where it should live:

```sh
mag main main            # one main account per provider
mag main codex-main
mag main                 # show the current main accounts
mag main clear           # unset (Claude: also turns the relay off)
mag main clear codex     # unset only one provider
```

For Claude, `mag main` also turns on the [relay](#relay-switch-only-the-usage): Claude Code
stays signed in to the main account and switching moves only the usage. Without the
relay (Windows, `mag relay off`), switching replaces the Claude Code login as before.

The main account is marked with ★ in `mag status` and `mag limits`. When magazine
picks the next account (`mag next`, the monitor, the pre-launch check), a usable main
account comes first. While a spare is in use, `mag watch` switches back to the main
account as soon as it is usable again, checked on its usage-API interval (default
5 minutes). For Claude the main account's own usage must be below `hotswap_threshold`;
for Codex its recorded cooldown must have ended. `mag auto` returns to the main account
only when it may check usage (not with `--no-probe`). A spare you picked with
`mag use` is left alone until it runs out.

Artifacts are published with the same login as the conversation, so one made while
a spare is active still belongs to that spare. Returning to the main account quickly
keeps that window short; it does not move Artifacts that already exist. This applies
only when the relay is off.

### Relay: switch only the usage

```sh
mag main main         # sets the main account and turns the relay on
mag main codex-main   # the same for Codex
mag relay status
mag relay off         # back to replacing the login on every switch (both, or `off codex`)
mag relay on          # turn it back on for the current main accounts
```

With the relay on, Claude Code is always signed in to the main account. Only its
conversation requests (`POST /v1/messages`) are sent with the credential of the account
whose usage is being spent (▶ in `mag status`). Artifacts, Remote Control, plugins,
and every other request keep the main account's login. Switching (`mag use`, `mag next`,
the monitor) changes only that paying account, and takes effect on the next request
without touching the Claude Code login.

How it works:

- Turning the relay on (`mag main` or `mag relay on`) adds `HTTPS_PROXY`, `NODE_EXTRA_CA_CERTS`, and `NO_PROXY` to the `env`
  of Claude Code's `settings.json` (backed up first), and signs Claude Code in to the
  main account. `mag relay off` restores the previous values. Restart open sessions
  after either.
- The relay listens on `127.0.0.1:47821` (`relay_port` in `config.json`). Enabling it
  registers a separate launchd service on macOS or a systemd user service on Linux,
  so `mag watch` is optional. The service restarts after a crash and reloads updated
  magazine code. Client settings are applied only after the relay answers a health
  check; a failed setup removes magazine's routing settings and reports an error.
  Systems without either service manager report an error and keep normal login
  switching available. `mag main clear` (or `mag relay off`) restores the previous
  settings and removes the service when neither provider uses it.
- Turning Claude relay off signs Claude Code in to the account whose usage was
  selected. If its credentials cannot be installed, the command reports the
  failure and reconciles the active account with the live login. Restart open
  Claude Code sessions after turning the relay off. The Magazine shell wrapper
  and `mag resume` discard an inherited Magazine proxy address when starting
  Claude Code, which then loads the current routing settings.
- If a relay stops, look for `relay audit:` in the log shown by `mag doctor`.
  These entries record the provider, triggering operation, step, result and process
  ID. They distinguish explicit shutdown from a failed setup or repair that
  restored the previous settings.
- To see and rewrite requests to `api.anthropic.com`, the relay uses a local certificate
  authority created with `openssl`. It is name-constrained to `api.anthropic.com`, its
  private key is deleted after signing, and only Claude Code is told to trust it.
- The environment is inherited by commands Claude Code runs. The relay opens only
  connections made by the Claude Code program itself; other programs (curl, Python,
  git…) are tunnelled unchanged, so their certificate checks are unaffected.
- A request is rewritten only when it carries the main account's own login. A
  credential the caller chose (for example the spare pre-check) is left alone. If the
  paying account's credential cannot be used, the request goes out on the main account
  and you are notified.
- It cannot be combined with another HTTPS proxy, and is not available on Windows yet.

Pointing Claude Code at the relay with `ANTHROPIC_BASE_URL` instead was tested and
rejected: Claude Code then turns off Remote Control and some tools.

#### Codex

Codex needs no certificate or proxy. `mag main CODEX_ALIAS` adds one line to the top of
Codex's `config.toml` (backed up first):

```toml
openai_base_url = "http://127.0.0.1:47822/backend-api/codex"
```

That moves only Codex's conversation traffic (the model list and responses) to the
relay, which forwards it to `chatgpt.com` over HTTPS. Remote control, Cloud tasks,
plugins and the account page keep going straight to OpenAI with the main login, so
`auth.json` always holds the main account. When a spare's usage is being spent, the
relay sends conversation requests with that spare's credential and account ID.

- Codex reads `config.toml` when it starts. Restart the Codex app, open sessions and the
  shared background server (`codex app-server`) after turning the relay on or off.
- Codex keeps one connection open for a conversation. After a switch, the relay closes
  connections made for the previous account once they have been quiet for 3 seconds;
  Codex reconnects and the next turn uses the new account.
- If the spare is rejected (401/403), the relay uses the main account for 10 minutes and
  notifies you.
- The relay listens on `127.0.0.1:47822` (`codex_relay_port`) in the same supervised
  service as the Claude relay. Enablement checks its health before changing
  `config.toml`; failure removes magazine's routing line. `mag main clear codex`
  removes the line again. An interruption can still require Codex to reconnect.
- Not available on Windows, or when `openai_base_url` / `OPENAI_BASE_URL` is already set.

## magazine server: the same accounts on every machine

For people who work on more than one computer and want every machine to draw on the same
set of accounts. One machine (the *server*) holds all saved accounts; the others
(*clients*) keep their own provider sign-in and send conversation requests through the
server, which decides for each request whose usage it spends.

```sh
# on the machine that will hold the accounts
mag server on                       # prints the `mag connect …` line, including the key

# on every machine that should use them
mag connect ssh://my-server --key mgz_…
mag push                            # move the accounts saved here to the server
mag login claude spare              # sign-ins from now on are stored on the server
```

`mag push` needs no new sign-in: saved accounts move as they are, and the one account
each provider CLI is signed in with on that machine is [lent](#the-sign-in-a-machine-uses-itself)
to the server instead of moved.

A browser sign-in of Claude can be renewed only until an end date fixed when it was made
(about a month). For accounts the server keeps, a long-lived token from `claude
setup-token` (a year, no renewal) avoids signing in again every month:

```sh
claude setup-token                                   # with claude.ai in the browser signed in as that account
pbpaste | mag login claude spare --token             # attach it to a registered account
pbpaste | mag login claude spare --token --email spare@example.com   # or register a new account with it
```

The token cannot read the account's email (it only carries the conversation scope), so
a new account gives it with `--email`. Neither the email nor the account can be proven
from the token; before registering, mag sends a one-token conversation and refuses a
token whose weekly reset and usage match an account already registered, the usual sign
of a token issued while the browser was signed in as someone else. Registering a new
account with a browser sign-in first and attaching the token afterwards was the only way
before: it needed a browser sign-in whose result was thrown away a minute later.

After `mag connect`, `claude`, `codex` and `agy` are started as usual. `mag status`,
`limits`, `list`, `use`, `next`, `remove`, `rename` and `login` act on the server's
accounts. `mag disconnect` returns the machine to its own sign-ins.

Those commands, and `mag connect`, wait up to 20 seconds for the server to answer,
checking again every second, before they report "no answer". A server that is running
can still take more than 2 seconds to answer when its machine is short of memory: on
2026-12-14 another job on the server's machine filled its memory and swap, and `mag status`
reported the running server as not answering after a single 2-second check.

### How a request is routed

The client side is the [relay](#relay-switch-only-the-usage) that already exists:
Claude Code and Codex stay signed in to the account of that machine, so Artifacts,
Remote Control, Cloud tasks and the account page keep working there. Only conversation
requests (`POST /v1/messages…`, Codex `/backend-api/codex/…`) that carry that machine's
own login are sent to the server, with the server key in place of the login. The server
replaces the key with the chosen account's credential and forwards the request to the
provider.

| Situation | What happens |
| --- | --- |
| The provider answers 429 or 401 for the chosen account | The server sets that account aside and re-sends the same request on the next one; the client sees only the final answer |
| Every account on the server is at its limit | The server answers 429 with a message naming the account that comes back first and when; the client passes it to Claude Code or Codex |
| No account on the server is usable for another reason (all waiting for a new sign-in, none registered, or the request was refused with 403) | The server answers 503 and the client sends the request with its own login |
| The server cannot be reached | The client sends the request with its own login, and notifies at most once an hour |
| The server key is rejected | Same; `mag connect` must be run again with the current key |

Falling back to the machine's own login keeps work going, and it means usage of that
account can be spent even when the server considered every account used up.

The server does not let the client fall back when every account is at its limit. Until
2026-12-10 it did, and the machine's own login was usually spent too: Claude Code then
stopped with that login's limit ("You've hit your weekly limit · resets …" with that
login's reset time). The message named neither the server nor its accounts, so it read as
a failure of the server's switching, with usage still left elsewhere. Claude Code shows the
server's 429 as `API Error: Request rejected (429) · magazine: …` and does not retry it.
The reply carries `X-Magazine-Account: -`, so relays older than this change also pass it
on instead of falling back.

### Which account pays

- Among usable accounts, the one whose **weekly window resets soonest** is used first:
  quota left at a reset is lost, so the quota that disappears first is spent first.
  An account whose window has not started yet comes last.
- **Model windows are separate.** When the usage endpoint reports a weekly window for one
  model (shown as `7d/Fable` in `mag limits`), requests for that model are served only
  from accounts with that window left, ordered by that window's reset. Other models
  ignore it, so an account whose `7d/Fable` is used up keeps serving other models.
- An account is skipped at `hotswap_threshold` (97%) of its 5-hour or weekly window.
  When the usage endpoint says metered billing is off, the threshold is
  `seven_day_threshold` (99.5%): such an account stops at the limit instead of billing,
  and the 429 it returns is retried on the next account.
- `mag use NAME` puts one account first until it reaches 100%; `mag use --auto` returns
  to the automatic order. The server also returns to the automatic order by itself once
  the chosen account runs out: its 5-hour or weekly window reaches 100%, or it is set
  aside by a limit. A spent model window such as `7d/Fable` does not count, because the
  account still serves other models. Only readings taken after the choice count, so a
  stale record does not undo a choice made by someone who knows the window has started
  again. Before 2026-12-14 the choice was dropped only for requests without a model
  window, which Claude conversations never are: a choice made on 12/10 outlived the
  account running out on 12/11, and when its week started again on 12/14 every model
  went back to it, ahead of accounts whose weeks reset sooner.
- Usage is read from the usage endpoint every `server_usage_interval` seconds (300), and
  from the rate-limit headers of every response in between.
- **A recorded limit is not trusted for long.** A limit can end upstream before the time
  the server recorded: a plan upgrade resets the windows, and the server only learns of
  it by measuring. An account set aside by a limit is measured again every round (300
  seconds), including long-lived-token accounts that are otherwise measured every 30
  minutes. When no account is usable for a request, the accounts whose readings are
  older than a minute are measured on the spot (each at most every two minutes) before
  the server answers. When a reading shows the window has room, the cooldown or set-aside
  is removed before its recorded end. A limit recorded less than five minutes earlier is
  kept regardless: the usage endpoint can lag behind the 429 that set it. `mag use NAME`
  on an account recorded as spent measures it at once.

  This was added after an account upgraded right after a 429 (2026-12-09) stayed set
  aside until its old reset time for over an hour while every other account was spent:
  requests went to the clients' own logins, which were spent too, and Claude Code showed
  their limit.
- Codex conversations hold one WebSocket per conversation. The account is chosen when
  the connection opens; when the order changes, connections that have been quiet for
  3 seconds are closed so the next turn reconnects on the new account.

### Antigravity CLI

`agy` offers no base-URL setting, so there is nothing to route. Instead, the shell
wrapper asks the server which account to use before `agy` starts and installs that
account's Google sign-in in the keychain; the sign-in the machine had before is kept and
restored by `mag disconnect`. Usage can only be measured by a machine signed in to the
account, so the client measures it after launch and reports it to the server.

### Why the server keeps the credentials

Anthropic and OpenAI refresh tokens are single-use: when two machines renew the same
sign-in, one of them is signed out. Handing account credentials to clients was therefore
rejected. The server is the only holder and the only one that renews them, and each
machine keeps a separate sign-in of its own.

Two consequences:

- `mag add` and `mag update` are refused on a connected machine for Claude Code and
  Codex, because they would hand the machine's own sign-in to the server. `mag login`
  signs in separately in a temporary profile and stores the result on the server.
- `mag push` moves the accounts saved on this machine to the server and deletes them
  locally. The account the machine is signed in with stays on the machine.

### The sign-in a machine uses itself

The account Claude Code (or Codex) is signed in with on a client cannot be moved: the
application on that machine keeps renewing it. So that the account still counts among
the server's accounts without a second sign-in, the client *lends* it: it sends the
server the current access token — never the refresh token — and sends the new one each
time the application renews it (checked every 60 seconds by the background service).

- The server lists the account as `↔ lent by HOST` and orders it like any other.
- A lent token cannot be renewed by the server. If the lending machine stays off or
  signed out past the token's lifetime (about 8 hours for Claude Code at the time of
  writing), the account is skipped until that machine is back.
- `mag login PROVIDER NAME` for the same account gives the server a sign-in of its own;
  lending for it then stops. This is the choice when the account must stay available
  while the machine is off.
- Codex has no long-lived token like `claude setup-token`, so a sign-in of the server's
  own is how a Codex account stays available without any machine. The server renews it
  two days before the access token expires (the token lasted 10 days when measured in
  December 2026), whether or not conversations arrive. Renewing only when a conversation
  needs it was rejected: the refresh token would sit unused for as long as Codex is not
  used, and a sign-in that has expired in the meantime is only discovered when someone
  needs it. A renewal that fails is logged on the server, at most once an hour.
  ChatGPT can also reject an access token days before its expiry ("Your authentication
  token has expired", 2026-12-12, with six days left). When a conversation is refused
  with 401, the server renews that sign-in within a second and puts the account back,
  at most once every 10 minutes because each refresh token works once. Before this, the
  account stayed set aside until two days before the expiry, and every machine sent its
  Codex conversations on its own sign-in meanwhile.
- A Codex account set aside by a recorded limit is measured again every round (300
  seconds) without spending a request. Codex usage otherwise only arrives in the headers
  of conversation responses, and an account set aside receives no conversations, so the
  record stood until its reset time even when the week had started again early. On
  2026-12-17 a plan change (pro to promax) started a new week, and the server kept the
  100% it had read on 12/15 and refused every Codex conversation with 429 until the
  recorded reset on 12/22. When the measurement fails, the access token has usually been
  revoked early (that day it was "token_expired"), so the server renews the sign-in, at
  most once every 10 minutes, and measures again.
- Codex's usage is read by running `codex app-server` with a temporary home. It starts
  copying plugins into that home in the background (git); the server stops it together
  with those child processes, and a home that still cannot be removed is left for a
  later sweep instead of replacing the reading with "Directory not empty".
- `mag disconnect` withdraws what the machine lent. `mag connect … --no-lend` never
  lends; the machine's own account is then only used by that machine's fallback.

When the server does not answer (unreachable, or a gateway error from the tunnel in front
of it), the relay waits 1, 2, 3, 4 and 5 seconds and sends the conversation to the server
again before it falls back to the machine's own sign-in. A server restart takes about three
seconds, and the tunnel in front keeps answering 502 for a few more; falling back at once
sent those conversations to an account that may be at its limit, and the 429 that comes
back is not retried by Claude Code. Waits adding up to 6 seconds still let a conversation
through to the fallback during a restart (2026-12-09). After the waits fail, the
server is left alone for 30 seconds so that not every request pays them.

A conversation is routed to the server only when it carries the machine's own sign-in;
a credential the caller chose itself (such as `CLAUDE_CODE_OAUTH_TOKEN`) is sent straight
to the provider. Conversations sent straight out while connected are counted in the log
(`remote[claude]: …`, one line per reason per hour), because otherwise nothing shows why
the machine's own account was charged. For the same reason, a sign-in from before its
last renewal is still treated as the machine's own for 12 hours, and a keychain that does
not answer for a moment does not make the relay forget the sign-in or the server key.

The relay opens only connections from Claude Code itself, found with `lsof` and `ps`;
connections from other programs pass through untouched, because opening them would fail
on the relay's certificate. On a busy machine those lookups can time out. A connection
whose sender cannot be found is opened as Claude Code's (after a second lookup with a
15-second wait): passing it through sent the conversation on the machine's own login
without a log line, and on 2026-12-09 several conversations stopped together with that
login's limit while the server had accounts left. Both cases are logged once an hour
with a count (`relay: …`).

Pointing Claude Code at the server with `ANTHROPIC_BASE_URL` and using the server key as
its token works for conversations, but Claude Code then has no login for anything else
and turns off Remote Control and some tools, so the relay remains the entry point.

### Connection and key

| URL | Transport |
| --- | --- |
| `ssh://[user@]host[:port]` | magazine keeps `ssh -N -L 127.0.0.1:47831:127.0.0.1:47830 host` open in its background service. No port has to be opened on the server; your ssh configuration (keys, `ProxyCommand`) is used |
| `http://host:port` | Plain HTTP. Prompts, responses and the key are not encrypted: use it only inside a network you trust, and start the server with `mag server on --bind ADDRESS` |
| `https://host[/path]` | For a TLS-terminating reverse proxy in front of the server |

The server listens on `127.0.0.1:47830` unless `--bind` / `--port` say otherwise
(`--server-port` and `--tunnel-port` on `mag connect` change the two ends of the ssh
forward). Every request except the health check needs the key. `mag server key` prints
it and `mag server key --rotate` replaces it, after which clients must connect again.
Anyone holding the key can spend the usage of every account on the server, and can add
or remove accounts; they cannot read the stored credentials through the server, except
Antigravity sign-ins, which are handed to clients by design.

### CI and other places that only send conversations

A CI job does not need magazine installed, and should not hold the server key: code and
prompts written by other people run next to it. Give it a *conversation-only* key
instead. Such a key can send Claude and Codex conversations and nothing else; every
`/_magazine/…` request with it is refused with 403.

```sh
mag server key --for ci          # prints the key named "ci" (creates it the first time)
mag server key --list            # names and creation dates
mag server key --revoke ci       # ends that key only; connected machines are unaffected
mag server key --for ci --rotate # replaces it
```

Claude Code needs two environment variables and no sign-in of its own:

```sh
ANTHROPIC_BASE_URL=https://my-server.example/claude
CLAUDE_CODE_OAUTH_TOKEN=mgu_…
```

Codex needs no sign-in either. It is pointed at the server as a model provider of its
own, with the key in an environment variable (tested with Codex 0.174.0):

```toml
# $CODEX_HOME/config.toml
model_provider = "magazine"

[model_providers.magazine]
name = "magazine"
base_url = "https://my-server.example/codex/backend-api/codex"
env_key = "MAGAZINE_KEY"      # the environment variable that holds mgu_…
wire_api = "responses"
```

A copied `auth.json` was rejected for CI: its refresh token is single-use, so the copy
has to be written back after every renewal, and a job that fails to do so signs the
copy out.

The job then draws on every account on the server, chosen per request by the same
rules as for a connected machine, so it keeps working for as long as one account has
usage left. There is no local sign-in to fall back on: when every account is at its
limit the request fails with 429 naming the first account back, and when no account is
usable for another reason it fails with 503. Features that need a Claude account of the job's
own (claude.ai connectors, Artifacts) are unavailable in this mode.

The server runs in the same supervised service as the relay (`com.magazine.relay` on
macOS, `magazine-relay.service` on Linux). Where no service manager is available, keep
`mag server run` running instead. On the server machine itself, `mag watch` and the
relay's own switching are idle: the server chooses per request and never changes that
machine's provider sign-in. To work on the server machine itself with the same accounts,
connect it to its own server (`mag connect http://127.0.0.1:47830 --key …`).

## Usage data and network access

| Operation | Data source / side effects |
| --- | --- |
| `mag limits`, `mag status` | Claude usage endpoint; can refresh stored inactive credentials. Codex uses recent observations and fetches current limits for the active account when missing, at least 60 seconds old, or past reset |
| `mag limits --refresh` | Fetches current limits for all Codex accounts through Codex app-server, including the active account; no inference request |
| Claude status-line hook | Reads the JSON Claude Code provides; the hook itself makes no additional API request |
| `mag watch` | Reads status-line and Codex session records, periodically checks Claude usage, and can pre-check a spare Claude account with a small model request; Codex switches also start the separate authentication monitor |
| `mag use`, `mag next`, `mag auto` | Can refresh expired stored credentials; `next` and `auto` can check Claude usage unless `--no-probe` is used |
| `mag add`, `mag login`, `mag update` | Provider authentication/profile operations; `login` opens the provider's own login flow |
| Any command, once a day | Asks the GitHub releases API for the latest magazine release in the background (`update_check`) |

`--no-probe` skips usage probing. It does not promise zero network traffic if activating
an account requires refreshing its credentials. No magazine-operated server or analytics
collector is used. Requests go to the relevant provider, or through that provider's CLI.

Codex usage is read through the installed CLI's `account/rateLimits/read` API in an
isolated temporary profile. It needs a CLI supporting external ChatGPT tokens and a
valid access token. This lookup does not run a model, rotate refresh tokens, or change
the running Codex session. If authentication needs renewal, the display explains it;
other lookup failures remain usage errors, not proof that the account is unusable.
Inactive accounts show their saved observations until `mag limits --refresh` succeeds.

Both `mag status` and `mag limits` reuse the last saved Codex usage when no newer
reading is available, including for inactive accounts and just after switching back.
They label it “last seen” / “current usage unknown”; the percentage is not reset to
zero when its recorded reset time passes. Observation timestamps come from the Codex
record or successful API lookup, not the time you display it. Older snapshots saved by previous magazine versions
retain their original timestamps, which may represent when magazine read the record.
An explicit `mag limits --refresh` failure keeps the previous value alongside the error.
`mag status --quick` still skips usage reads.

Usage snapshots share the existing account-specific `state.json` storage. Switching
away also saves available usage before replacing the active credentials, provided the
active account matches magazine's tracked account. This uses the same lookup as the
display, including a current-limits request when needed. The local reader costs one directory traversal and metadata
lookup per session file, sorting that list, then reading at most the 20 most recently
modified JSONL files. Inactive accounts only read their saved snapshots. Historical
snapshots are for display, not evidence of current availability or an automatic-switch
decision. The existing session reader filters records by switch time; it does not prove
account ownership for concurrent Codex processes left running across a switch.

The Claude usage endpoint and credential storage details can change independently of
magazine. A usage endpoint returning HTTP 429 is treated as unavailable information,
not proof that inference is blocked. Model-specific weekly usage is displayed separately
from the account-wide window.

## Automatic switching

Run `mag watch` in a separate terminal, or enable the installer-provided background service.
The monitor switches accounts when reported usage reaches the threshold. It does not
prevent all rate-limit interruptions or enforce a billing cap; usage may change between checks.

An explicit `mag use <name>` keeps that account selected until an account-wide
usage window reaches **100%**, even if the configured switching threshold is lower.
This applies to both background monitoring and the pre-launch check, and survives
monitor restarts. Selecting an account also clears its previous cooldown; using
the same name again reaffirms the choice. For Claude, a status-line limit must be
confirmed against that account's usage before it can override a manual selection.
After switching to another account, the usual thresholds apply again.

Configuration is read from `config.json` in the magazine data directory:

| Key | Default | Meaning |
| --- | --- | --- |
| `hotswap_threshold` | `97.0` | Reported usage percentage at which the monitor considers switching |
| `five_hour_threshold` | `99.5` | Five-hour usage threshold when selecting candidates with probing; Claude subscriptions no longer report a five-hour window, so it applies only when one is reported |
| `seven_day_threshold` | `99.5` | Weekly usage threshold when selecting candidates with probing |
| `warm_threshold` | `50.0` | Claude usage (highest reported window) that triggers a spare-account pre-check |
| `warm_model` | `claude-haiku-4-5-20251001` | Model used for that pre-check; availability depends on the provider |
| `min_switch_interval` | `20` | Minimum interval in seconds for the Claude hot-swap guard |
| `poll_schedule` | `[[90, 3], [80, 8], [0, 20]]` | Usage threshold / seconds between local checks |
| `update_check` | `true` | Check GitHub for a newer release once a day |
| `relay_port` | `47821` | Claude relay port on `127.0.0.1` |
| `codex_relay_port` | `47822` | Codex relay port on `127.0.0.1` |

For example, `{"hotswap_threshold": 95.0, "warm_threshold": 101.0}` switches earlier
and prevents the usual 0–100% usage signal from triggering a model pre-check.
This does not disable other provider requests.

CLI options include `mag watch --threshold 95 --api-interval 300`.
Stop a foreground monitor with Ctrl-C.

## Session recovery

`mag stalled` scans the last 24 hours of local Claude Code transcripts for recognized
limit or login-error messages. `--hours 72` extends the window. It is a heuristic over
recorded text: it does not detect every possible failure, and a recorded error is not
proof the session is still unusable.

`mag resume <session-id>` searches the last 72 hours, selects an account, changes to
the recorded working directory if it still exists, and runs `claude --resume` with
the session ID. `--dry-run` previews the command; it can still change the current
directory inside its short-lived process, but does not activate an account or launch Claude.

For specialized Workflow recovery, magazine looks for a script under the session's
`workflows/scripts/` directory with a `-wf_<run-id>.js` suffix and a corresponding
`subagents/workflows/<run-id>/journal.jsonl`. It supplies a continuation instruction
using `scriptPath` and `resumeFromRunId`. **The original Workflow runtime must support
those parameters and replay semantics.** magazine does not supply that runtime or
implement agent-result caching. Use `--no-workflow` for plain Claude session resume.
There is no general token-savings guarantee.

## Data locations

The default data directory is the user's `.config/magazine`. An existing
`.claude-magazine` directory takes precedence for compatibility. `MAGAZINE_HOME`
overrides both. `accounts.json`, `state.json`, `config.json`, `live/`, `logs/`, and
file-backed `secrets/` live there, and on a magazine server also `server-usage.json`
(the last usage reading per account). `mag doctor` prints the log path in use.

See [SECURITY.md](../SECURITY.md) for credentials and temporary login files.

## Uninstall

First run `mag disconnect` (on a machine connected to a magazine server), `mag server off`
(on the server) and `mag main clear` while the command is installed, to restore provider
routing and remove the relay service. Then remove saved accounts with `mag remove <name>`.
This also removes their magazine credential entries; deleting the source alone does
not remove Keychain entries. It does not sign out the provider's active account.

Stop and remove any monitor you enabled:

- macOS: `launchctl bootout gui/$(id -u) "$HOME/Library/LaunchAgents/com.magazine.watch.plist"`, then remove that plist.
- Linux: `systemctl --user disable --now magazine-watch`, remove the user `magazine-watch.service` file, then run `systemctl --user daemon-reload`.
- Windows PowerShell: `Stop-ScheduledTask -TaskName magazine-watch`, then `Unregister-ScheduledTask -TaskName magazine-watch`.

Remove magazine's source line from your Bash/Zsh configuration, or remove
`.config/fish/conf.d/magazine.fish` if installed. Restore the previous `statusLine`
entry and hook script from their `.bak.*` files, preserving any newer unrelated settings;
if no previous entry existed, remove magazine's `statusLine` entry and generated hook.

You can then remove the installed command, the source clone, and the magazine data
directory you identified above. Review these exact locations before deleting anything.
Your provider CLI configuration and active login should remain in place.
