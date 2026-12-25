# Codex Telegram Bridge

Status: local prototype. Development steps 1 and 2 have an initial implementation
and validation, step 3 has an integration evaluation and offline Chat Automation
adapter, and local persistence from step 4 is implemented. The operator confirmed
a live, fixed-response Telegram–Codex round trip and a single supervised user-text
exchange and multi-turn session. Supervised plain-text follow-ups, turn-only
stop and encrypted one-time chat pairing are implemented. The operator confirmed
that the saved pairing worked. Fixed Telegram approval notifications are
implemented and verified with actual Codex and a synthetic Telegram transport.
The operator confirmed the bounded `--chat` mode supports live free-text
dialogue with startup consent and no per-message local confirmations. The
`--agent` mode uses the native Codex workspace-write sandbox and one-time
Telegram decisions for eligible file approval requests. The read-only variant
remains available as `--agent --read-only`.
Outgoing answers use native Telegram formatting entities. Approval denials
include command and reason details, and a typing indicator is refreshed during
active turns. The optional network mode uses a native Codex proxy and explicitly
selected public development hosts.
The workspace agent can resume its own saved Codex conversation and supports
`/status` and `/new` in the paired Telegram chat. Automatic sessions now queue
new messages while Codex is busy, split long formatted replies, retry temporary
Telegram read failures, and report session completion or errors in the chat.
Workspace agent sessions display a pinned status panel with live Codex metadata.

## Launch from a project directory

Install the launcher from the repository root.

```sh
tools/codex-telegram-bridge/install.sh
```

The installer creates `~/.local/bin/codex-tg` as a symlink to this checkout.
Keep the checkout at its installed path. On Linux the launcher uses the
system Python with `python3-gi`, `gir1.2-secret-1` and an available Secret
Service such as GNOME Keyring, plus the Python dependencies listed below.
These components were already available on the operator's computer.

Start the workspace agent from a project directory.

```sh
cd ~/work/my-project
codex-tg
```

The first launch asks for the Telegram bot token, verifies the bot and stores
the token through libsecret in the system keyring. Later launches read that
credential. Startup consent and the existing paired-chat verification apply
to each session. To replace the saved token, run `codex-tg --set-token`.

For an ongoing session without a bridge time or reply-count limit, use:

```sh
codex-tg --unlimited
```

The workspace agent then waits for Telegram requests until `/quit` or local
shutdown. Both the pinned panel and `/status` show an unlimited session.
This mode also allows a model turn to continue until its terminal event,
without the normal bridge turn-wait timeout. Approval decisions still expire
after 60 seconds, and network operations retain their transport timeouts.
`--unlimited` is an explicit option for each launch and cannot be combined
with `--turns` or `--minutes`. Session command approvals remain in memory
until the bridge closes or a new dialogue is started.

The computer and bridge process must stay running to receive messages.
Sleep, shutdown, an unrecoverable connection error or termination of the
process ends availability. A later launch with the same project resumes its
saved conversation after startup consent.

The current directory is the default workspace. An explicit path is also
accepted as `codex-tg /path/to/project`. Each resolved workspace has its own
saved Codex thread. The encrypted chat binding keeps the selected model and
permission settings for each project, and the launcher restores them when
they are omitted from the command line. Existing bindings are migrated
automatically while retaining the previously selected conversation.

Optional settings can be supplied on the command line.

```sh
codex-tg --model gpt-6.1-sol --network-host github.com
codex-tg --turns 30 --minutes 90
codex-tg --new-session --read-only --offline
```

A new project starts in the workspace-write sandbox with command networking
disabled. `--new-session` creates a fresh thread for that project and uses
the defaults plus explicitly supplied settings. Changing an existing thread's
filesystem or network permissions requires `--new-session`. The model can
be changed while continuing the same thread. An unfinished prior turn still
requires an explicit new session for its project. `/quit` ends the current
session and a later `codex-tg` launch in the same project resumes its context.

## Running the local prototype

Requires Python 3.11+ on Linux and an authenticated Codex CLI. The prototype was
validated with Python 3.12.3 and Codex CLI 0.178.0. The saved Telegram binding
uses authenticated encryption from `cryptography`, and answer formatting uses
`markdown-it-py`. Both dependencies are listed in `requirements.txt`.

From this directory, run the automated tests and the optional live smoke test:

```sh
python3 -B -m unittest discover -s tests -v
python3 -B smoke.py
```

The tests use a deterministic fake App Server subprocess with synthetic messages.
The smoke test uses the configured Codex account and makes real model requests
with synthetic prompts in a temporary directory. It verifies a first turn,
continuation after restarting the server, persistent message deduplication,
interruption of a live turn, a synthetic Chat Automation update through the
offline adapter, cancellation of a real file approval request, and context
continuity in an ephemeral reviewed Codex thread. Codex
may retain the corresponding session history in its normal local storage after
the temporary workspace is removed.

To try the interactive mock adapter, explicitly select a local directory, for
example a disposable workspace:

```sh
workspace=$(mktemp -d)
python3 -B demo.py "$workspace"
```

Enter `/prompt TEXT` to start a turn, `/status` to inspect its state, `/stop` to
interrupt it, and `/quit` to close the local client. The terminal prints the
thread ID at startup. To resume that thread from the same directory, run
`python3 -B demo.py "$workspace" --resume THREAD_ID` with the printed ID.
The selected directory must still exist. Follow-up prompts use the same thread.

To opt into one-time local review of workspace file additions and updates, run
the terminal driver interactively:

```sh
python3 -B demo.py "$workspace" --review-file-changes
```

When Codex requests approval for an eligible file change, the trusted terminal
displays the complete escaped preview and a short review code. Enter
`/review-accept CODE` to allow that one proposed change or `/review-cancel CODE`
to cancel it. `/stop` also cancels a pending review; after 60 seconds without a
decision the request is cancelled. These local terminal commands are intercepted
before they become mock chat messages. The request must match the active thread,
turn and file item, and its paths must resolve inside the selected workspace.
Ambiguous paths, moves, deletes, session-wide write grants or incomplete/oversized
previews are rejected in this initial review implementation.

For durable local session state, create a private directory outside the selected
workspace and pass the same state file on subsequent runs:

```sh
state_dir=$(mktemp -d)
python3 -B demo.py "$workspace" --state "$state_dir/session.sqlite"
```

The optional SQLite file binds the workspace, mock operator, chat and Codex
thread. After the first dispatched turn, a normal restart resumes the bound
thread automatically. A session closed before its first turn starts a new thread
on the next launch, since Codex may not have saved the unused thread. A terminal
event must be observed before an in-flight turn can be considered finished.
If the process crashes before that event, startup with the same state file
fails closed. Inspect the old thread locally in Codex before starting a new
session. The bridge never retries a previously claimed message automatically.

The prototype accepts messages only from its configured mock operator and chat,
with a positive direct-message flag, a unique message ID and an explicit command.
The local terminal supplies those fields. Raw protocol frames, tool output,
approval payloads and stderr are excluded from adapter output.

### Current implementation boundaries

- The App Server runs as a child process over private stdio pipes, with the
  selected workspace and a read-only sandbox. The bridge checks the returned
  workspace, sandbox, network restriction and manual approval reviewer before
  sending prompts. It inherits the local approval policy and does not send
  per-turn permission overrides.
- Command approvals and file approvals without an explicit local review are
  cancelled. Permission requests receive an empty turn-scoped grant, and other
  server requests receive an RPC error. With the opt-in terminal review, the
  reviewer may approve a single eligible file change through Codex's own
  approval protocol. Session or persistent approval grants are excluded.
- Progress consists of completed commentary messages and turn status. Answers
  are bounded plain text; terminal controls are removed. A provider can still
  include sensitive information in a natural-language answer, so the mock
  adapter is for local testing only. Existing Codex configuration and enabled
  tools may access data according to their own permissions.
- Optional SQLite state persists the session binding, command message IDs and
  whether a turn has an unconfirmed outcome. The file has owner-only access
  and concurrent use is rejected. Prompt text, answers, and approval data are
  excluded. State storage is currently intended for synthetic local data.

## First supervised Telegram request

After the dedicated account's fixed round-trip check passes with reply-only
permissions, try a single locally reviewed text request in a disposable workspace:

```sh
workspace=$(mktemp -d)
python3 -B reviewed_telegram.py "$workspace"
```

Enter the bot token at the hidden prompt. Confirm that the participants consent to
this chat and Codex processing by typing `CONSENT`. On the first run, send the
displayed `CODEX PAIR ...` code from the operator account to the dedicated agent
account, press Enter, and type `PAIR` locally to save the binding. Then send a
short, non-sensitive test prompt as ordinary text and press Enter. Review the
exact prompt and type `RUN` to submit it. Review the completed answer and type
`SEND` to relay that one answer to the same private chat.

Subsequent runs verify the saved binding and prompt for ordinary text immediately.
Old pending bot updates are acknowledged and ignored before the terminal is ready;
the last handled message identifier is saved before dispatch. The binding contains
only the bot, account, connection, chat and operator identifiers and the message
watermark. It is authenticated and encrypted in the local state directory, with
its key in the separate local configuration directory and owner-only permissions.
The bot token and message content are excluded. Use `--pair` only to deliberately
replace a binding after changing the account, bot connection, or authorized chat.

This mode uses one ephemeral, read-only Codex thread, rejects approval requests,
and confirms connection status before processing and sending. The live bridge
keeps no saved message content or conversation history. The operator must remain at
the terminal during the test. See [Telegram integration evaluation](TELEGRAM.md)
for the data handling and remaining integration boundaries.

For follow-up prompts in one locally supervised conversation, request multiple
turns at startup (one to five):

```sh
python3 -B reviewed_telegram.py "$workspace" --turns 3
```

Enter the token and scoped consent once. The saved pairing is reused across
launches. Send ordinary text as a new message in the same private chat when the
terminal is ready for the next turn. Confirm `RUN` and `SEND`
per turn. The same ephemeral Codex
thread retains conversation context for the duration of this session. Type
`END` at the next request prompt to finish early. The selected chat and operator
are bound by the saved local pairing. A `/stop` message from the same chat interrupts
a locally approved running turn and returns to the idle conversation when Codex
confirms completion of the interruption. `/quit` finishes the session, and
`/status` displays idle status in the local terminal. Subsequent changed
connections or observed edits/deletions invalidate the session, and a message
ID is processed at most once in that session. The turn limit counts completed
reviewed replies. The local session expires after
a bounded period, at most 15 minutes, and its context is not resumed after the
process closes.

### Dialogue test without per-message terminal confirmations

To test the phone-only message flow with real Codex and a fresh empty workspace:

```sh
workspace=$(mktemp -d)
python3 -B reviewed_telegram.py "$workspace" --turns 3 --dialog-test
```

Enter the bot token and confirm `CONSENT` once at startup. After the saved chat
binding is verified and the client is ready, send `Привет`, `Сколько будет 2 + 2?`,
or `Как дела?` in the bound private chat, one message at a time. This mode polls
automatically, with no per-message Enter, `RUN` or `SEND`. It sends a fixed
synthetic instruction to Codex for each matching test question and verifies the
exact expected answer before sending. Other messages receive the fixed help
text without reaching Codex. The configured turn limit includes help replies.
Use `/quit` to end the test early. The empty workspace and default approval
denial are required.

### Free-text dialogue

To send arbitrary text to a real Codex thread and receive its replies without
per-message terminal interaction, run:

```sh
workspace=$(mktemp -d)
python3 -B reviewed_telegram.py "$workspace" --turns 5 --chat
```

Enter the bot token and `CONSENT` at startup. When the saved pairing has been
verified and the client is waiting for a message, the paired operator can ask
any text question and send follow-ups in the same private chat. Replies are sent
automatically. `/stop` interrupts a turn, `/quit` closes the conversation, and
the session expires after at most 15 minutes or five completed replies.

This mode uses the App Server's empty environment selection alongside its
read-only sandbox and manual approval policy. It disables local execution,
hosted search, apps, plugins, and inherited MCP servers for the child process.
Startup verifies the effective configuration, empty environment list and empty
MCP tool/resource inventory before dispatching any chat prompt. The model may
still receive the user's global Codex instructions. The bridge does not change
the global CLI configuration or store chat content.

### Workspace agent

Select a project you own or start with a disposable workspace:

```sh
workspace=$(mktemp -d)
printf 'Project name is Cedar.\n' > "$workspace/notes.txt"
python3 -B reviewed_telegram.py "$workspace" --turns 5 --agent
```

Enter the bot token and `CONSENT` at startup. Send ordinary messages in the
paired chat. Ask Codex to read `notes.txt`, create a file or make a directory.
App Server runs the ordinary agent in a named workspace-write sandbox, allowing
routine filesystem changes and commands inside the selected workspace. The
minimal runtime remains readable. Other workspace roots and writes to protected
project metadata (`.git`, `.agents`, `.codex`, `.aws`) are blocked. Startup
validates the effective permission profile and approval policy. Command network
access is disabled by default.

### Conversation lifecycle

For a longer workspace session with context that survives a bridge restart:

```sh
python3 -B reviewed_telegram.py "$workspace" --agent --resume --minutes 60 --turns 20
```

Use the same workspace and permission options when relaunching with `--resume`.
Saved threads are selected separately for each resolved workspace.
The first launch for a project starts a resumable Codex conversation, and later
launches continue it after startup consent. Codex stores the conversation in its normal
local history. The bridge stores only the thread identifier, selected workspace,
permission scope and pending-turn state for each project in the encrypted chat binding.
The ordinary `--agent` mode without `--resume` retains temporary conversation
behavior.

The default workspace session limit is 20 completed replies and 60 minutes.
Use `--turns` (1–50) and `--minutes` (1–120) to specify other limits. In Telegram:

- `/start` refreshes and pins the session status panel.
- `/status` reports the current agent state, reply count, time remaining, queue size and
  whether the context is saved, including during an active turn.
- `/new` starts a new conversation in the same workspace, interrupting a current
  turn first and waiting for Codex to confirm it has stopped. The local session's
  time and reply limits continue to apply.
- `/stop` interrupts the current turn and clears queued messages. `/quit` ends
  the locally authorized session. `/new` also clears queued messages.

The workspace agent automatically sends and pins one status message after
local consent and successful thread startup. It edits that message to show
the selected workspace, effective model, latest reported context usage,
available Codex quota windows, session limits, queue size and agent state.
Unknown telemetry is displayed as unavailable. `/start` refreshes the same
panel if necessary. It does not start an agent outside the locally authorized
session. `/quit`, expiry, normal completion and graceful local termination
attempt to unpin that specific message and mark it as closed. If the process
is forcibly killed or Telegram cannot be reached, the saved message identifier
allows recovery on a later launch with the same binding.

If the saved workspace or permissions differ, or a previous turn has no
confirmed terminal event, use the local `--resume --new-session` option to
explicitly start over. Old pending Telegram updates are discarded at startup,
and previously handled prompts are never automatically replayed.

During automatic sessions (`--agent`, `--chat`, and `--dialog-test`), messages
received while Codex is busy wait in an in-memory queue and are handled in
Telegram update order. Session controls take priority over waiting prompts.
The queue is limited to 50 pending messages; exceeding the limit stops the
session with an error notification. Pending messages are discarded when the
session ends or the process restarts. Long replies are rendered once and sent
in successive messages of at most 4096 UTF-16 units with adjusted formatting
ranges. All parts of one response count as a single completed reply.

Temporary Telegram polling failures get up to five attempts during an active
session; connection metadata reads get up to three attempts. A failed message delivery remains uncertain, so the bridge
ends the session rather than automatically repeating the send or the prompt.
The bridge reports `/quit`, the time or reply limit, and processing failures
to the bound chat when the connection can still be verified. If notification
delivery fails, the local terminal reports it.

For new messages from the bound operator, the bridge forwards the visible
`text` field without interpreting Telegram formatting, embedded link metadata,
or quoted-message context. A message without text receives a fixed unsupported
media reply while the session is waiting for input. This reply consumes no
Codex turn. The bridge does not download media.

For eligible file and command approvals, Telegram shows an inline keyboard
with **Разрешить один раз** and **Отклонить**. Command requests display the
command in a literal code block, the working directory and the reason below
it. Ordinary command requests also have **Разрешать в этой сессии**. This stores
the exact command, working directory, environment and requested permission
scope in memory until the local session ends. Later matching requests receive
the native one-time `accept` decision automatically. A new dialogue or restart
clears the stored approvals. For mandatory fresh human approval requests, only
one-time decisions are offered. To require file review for edits, use
`--agent --read-only`.

Button presses must come from the bound operator on the exact approval
message. The internal review identifier is embedded in the button. The
existing `/approve CODE` and `/deny CODE` commands remain supported for older
messages. Requests expire after 60 seconds and their buttons are cleared
on resolution or session cleanup. Command refusal allows Codex to continue
where the server supports `decline`. Expiry and `/stop` cancel the pending
request and interrupt the turn. `/quit` ends the session.

The working directory must resolve inside the selected workspace. Requests
with incomplete, oversized or credential-containing previews are cancelled
and reported. Session approval caching is used only after an explicit button
press for the displayed command and permission scope. Persistent policy
amendments are not selected.
Separate broad permission grants retain their denial behavior.
File requests that cannot be shown completely in one Telegram message are
cancelled.

### Network access and output presentation

To clone a public repository hosted on GitHub through the native sandbox proxy:

```sh
python3 -B reviewed_telegram.py "$workspace" --turns 5 --agent --network-host github.com
```

Repeat `--network-host` at startup to authorize additional supported public
development hosts. The current supported list is defined in `app_server.py`
and includes public Git hosting and package registry domains. The profile uses
exact hosts, disabled private-network access and no broad permission grants.
The operator sees the selected destinations before `CONSENT`. An unlisted
destination remains blocked. The prototype does not accept wildcard or arbitrary
remote network permission expansions. See the [Codex permissions guide](https://learn.chatgpt.com/docs/permissions).

Model answers are rendered from Markdown into Telegram text and formatting
entities for headings, lists, links, emphasis, code and readable tables. The
bridge verifies the actual visible text returned by Telegram. Link previews are
disabled. On turns that take longer than a moment, the Telegram typing action is
refreshed while Codex is running and stops being refreshed during file review or
when the turn ends. Typing expires on its own if a turn is cancelled. Failure of
the optional typing indicator does not prevent an answer.

On Linux, check the installed CLI's sandbox before trying `--agent`:

```sh
codex sandbox -- /bin/true
```

For Ubuntu AppArmor setup, see the [Codex sandbox documentation](https://learn.chatgpt.com/docs/sandboxing).

### Approval notifications in Telegram

During a running reviewed turn, the bridge sends fixed status messages for
Codex approval requests to the bound private chat. Command and permission
requests are denied and reported. File requests are denied by default; enable
the existing local file reviewer for a disposable workspace to test a pending
request and its resolution:

```sh
workspace=$(mktemp -d)
python3 -B reviewed_telegram.py "$workspace" --turns 2 --review-file-changes
```

Send an ordinary message asking Codex to create `approval-test.txt` containing
`TEST` using `apply_patch`, then confirm `RUN` locally. If Codex requests file
approval, Telegram receives a pending notification. The complete preview and
review code appear in the terminal. Use `/review-accept CODE` or
`/review-cancel CODE` locally, or send `/stop` in Telegram to cancel the turn.
Telegram receives the corresponding status. The bridge checks the active
reply-only connection before sending each notification. File paths, diffs,
review codes and command arguments stay in the local approval interface.
The regular prompt and answer reviews still use `RUN` and `SEND`.

See [App Server validation findings](FINDINGS.md) for the protocol observations,
test results and remaining work before a messenger integration.
See [Telegram integration evaluation](TELEGRAM.md) for the documented profile
automation option, platform conditions and offline adapter verification.

## Motivation

Use Telegram as an alternative interface to a locally running Codex agent.
Continue a coding conversation from a phone without depending on the Codex
desktop application or keeping its terminal UI open.

The agent runs on the user's own computer, with access to explicitly selected
working directories. Telegram is only the communication interface, not a tool
that Codex calls. The initial use case is personal remote access; team
integration and a permanently hosted agent are future possibilities.

## Desired experience

- Start a coding session with a selected local project.
- Send a prompt from a dedicated chat and continue the conversation with
  follow-up prompts.
- Receive useful progress updates and final answers, without flooding the
  chat with raw terminal output or private data.
- Inspect session status, interrupt a running turn, and resume a saved session.
- Review proposed changes and handle requests for approval without weakening
  Codex's existing sandbox or approval rules.
- Receive explicitly selected artifacts when appropriate.

The intended Telegram experience is a regular, clearly identified agent
account rather than a Bot API bot. Whether that integration is permissible
under Telegram's current terms and the consent requirements must be verified
before connecting a real account or forwarding any real chat content.

## Proposed architecture

```text
Dedicated user chat
        |
Messaging adapter
        |
Local bridge (session state and policy)
        |
Codex App Server
        |
Selected local project / workspace
```

The bridge should remain independent of any specific messenger. Codex App
Server is the proposed integration point rather than scraping its terminal UI.
The initial design uses a local service only; the Codex process is not exposed
as a public network endpoint.

Proposed stack: Python with asyncio and, if persistence is needed, SQLite.
Telegram client library selection is deferred until the integration requirements
and applicable platform rules have been checked.

## Boundaries for the MVP

- One dedicated private chat and one explicitly authorized operator.
- Only new messages from that operator in the paired chat are eligible as
  prompts. The bridge uses the visible text. Forwarded messages do not trigger
  reserved session or approval controls.
- Use only preselected local workspaces and retain default sandbox restrictions.
  No direct remote shell interface or unattended privilege escalation.
- Require explicit per-request approval from the authorized reviewer for
  commands requiring additional access. Workspace agent sessions use the paired
  Telegram operator; supervised local modes use their existing local reviewer.
  Approval expiry and session boundaries continue to apply.
- Do not relay credentials, session tokens, raw logs, or unrelated files.
  Keep a clear stop control and fail closed on ambiguous identity or state.
- Do not read other conversations or collect their history; do not connect real
  chat content until platform terms and the necessary consent are satisfied.

## Development plan

1. Investigate the documented Codex App Server interface. Validate a local
   interaction with a disposable test workspace: start a conversation, send a
   harmless prompt, observe progress, and test session continuity.
2. Build a transport-independent prototype with a local mock messaging adapter.
   Verify cancellation, response rendering, session state, and approval handling.
3. Evaluate the Telegram integration options and applicable terms. Only then
   consider a narrowly scoped, explicitly authorized private-chat integration.
4. Improve reliability, persistence, and output formatting based on personal use.

## Out of scope for now

- Team-wide chats or multiple operators and agents.
- Reusing an already-running Codex desktop session.
- A hosted service or a public remote execution endpoint.
- Replacing the Codex desktop app or implementing a new agent runtime.

## References

- [Codex as a platform](https://developers.openai.com/blog/codex-as-a-platform)
- [Telegram Database Library (TDLib)](https://core.telegram.org/tdlib/)
- [Telegram API Terms of Service](https://core.telegram.org/api/terms)
- [Telegram Terms of Service for Content Licensing](https://telegram.org/tos/content-licensing)
