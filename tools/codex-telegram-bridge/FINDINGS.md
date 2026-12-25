# Local App Server validation

Validated on 2026-12-21 with Codex CLI 0.178.0 and Python 3.12.3, using a fresh temporary workspace outside the project repository. The CLI's existing model selection, credentials and approval policy were inherited. No Telegram account or real chat content was involved.

## Protocol observations

The [App Server documentation](https://developers.openai.com/codex/app-server/) describes newline-delimited JSON-RPC messages over stdio. The installed CLI offers the following command to generate its version-specific JSON schemas:

```sh
codex app-server generate-json-schema --out /path/to/temporary/schemas
```

The initial independent probe launched `codex app-server --listen stdio://`, called `initialize`, sent `initialized`, and created a thread. The response confirmed the expected workspace and effective policy:

```json
{
  "sandbox": {"type": "readOnly", "networkAccess": false},
  "approvalPolicy": "on-request",
  "approvalsReviewer": "user"
}
```

The first synthetic prompt asked Codex to reply with and remember the phrase `SILVER PINE` without using tools. `turn/start` returned a turn ID. Notifications included `turn/started`, `item/started`, `item/agentMessage/delta`, `item/completed` and `turn/completed`. The completed assistant item contained the expected phrase, and the turn had status `completed`.

A fresh App Server process successfully resumed the same thread via `thread/resume` and answered a second prompt with the remembered phrase. The bridge's live smoke test repeats this using `thread/read` before `thread/resume`, checks the original directory, and excludes historical turns from the resume response.

### Early interruption race

The first live interruption attempt failed with RPC code `-32600` and message `no active turn to interrupt`. In this version the `turn/start` response can precede `turn/started`, so the returned ID alone is insufficient to know that interruption is available. The bridge now keeps the session in `starting` until the matching notification arrives. An early stop is queued and sent as `turn/interrupt` once the turn starts. The session remains busy through the corresponding `turn/completed` notification. The corrected live test observed a successful interrupted turn.

## Prototype validation

| Scenario | Verification | Result |
| --- | --- | --- |
| Initialize, start thread, response and lifecycle notifications | Actual CLI, temporary workspace | Passed |
| Resume after restarting App Server | Actual CLI, exact remembered text | Passed |
| Cancel a live model turn | Actual CLI, queued early stop | Passed |
| Terminal adapter status and shutdown | Actual CLI, piped local input | Passed |
| Identity, direct-message flag, explicit command and duplicate rejection | Fake stdio server | Passed |
| Busy state, interrupt, stale events, follow-up turn | Fake stdio server | Passed |
| Command and file approval denial, empty permission grant, unsupported request | Fake stdio server | Passed |
| Completion rendering, control-character filtering and bounds | Fake stdio server | Passed |
| Server disconnect and unsafe policy/workspace rejection | Fake stdio server | Passed |
| Persisted binding, duplicate rejection and restart | Fake stdio server and actual CLI | Passed |
| Unused session restart | Fake stdio server and actual CLI | Passed |
| Unconfirmed turn, storage failure, exclusive use and private permissions | Fake stdio server and local SQLite | Passed |
| Chat Automation authorization, filtering, duplicate rejection and revocation | Synthetic Bot API-shaped updates and fake stdio server | Passed |
| Chat Automation message to assistant response and connection revocation | Synthetic updates and actual Codex CLI | Passed |
| Fixed Telegram–Codex round trip | Operator-confirmed live dedicated profile | Passed |
| Local file change preview and one-time accept/cancel | Fake stdio server | Passed |
| Local file approval cancellation | Actual CLI, temporary workspace | Passed |
| Ephemeral reviewed thread and completed response | Actual CLI, synthetic prompt | Passed |
| Single reviewed Telegram request, input/output confirmation, scope and revocation | Synthetic Telegram API results | Passed |
| Single reviewed user-text exchange from Telegram | Operator-confirmed live test | Passed |
| Supervised follow-up turns and scope invalidation | Synthetic Telegram API results | Passed |
| Ephemeral reviewed context continuity | Actual CLI, two synthetic prompts | Passed |
| Supervised multi-turn Telegram exchange | Operator-confirmed live test | Passed |
| Scoped follow-up commands and active stop/revocation | Synthetic Telegram API results and fake stdio server | Passed |
| Remote stop logic interrupting a real local Codex turn | Synthetic Telegram stop event, actual CLI | Passed |
| Plain-text follow-ups and stop preserving the local thread | Synthetic Telegram results and fake stdio server | Passed |
| Context after a stopped turn | Synthetic Telegram stop event, actual CLI | Passed |
| Approval status delivery, connection rights and content exclusion | Synthetic Telegram API results and fake stdio server | Passed |
| Pending and cancelled file approval notifications | Actual CLI, temporary workspace, mocked Telegram transport | Passed |

The ninety-four automated tests run without invoking a real model or Telegram account. They cover bot metadata, encrypted pairing and conversation state, reviewed and automatic dialogue, polling recovery, the native workspace and network profiles, scoped approval decisions, formatted replies, rejection reports, typing actions and lifecycle controls. The approval cases validate wire responses against a deterministic fake server using the installed CLI's generated schemas. Actual Codex approvals, network behavior and conversation resumption were also verified in disposable workspaces using mocked Telegram transport.

A local operator ran the bot checker against the dedicated Telegram account. Telegram reported that Chat Automation was enabled, but the pending connection notification was absent even after reconnecting. The deliberate synthetic-message probe successfully identified the associated profile connection as active and confirmed reply permission. Additional rights were initially present. The operator adjusted the connection and the repeated live probe confirmed no additional rights. A separate local Codex test in a disposable workspace produced the expected fixed response for the round-trip check. The operator confirmed the complete live Telegram–Codex–Telegram test succeeded. No real Telegram conversation has been relayed to Codex by these checks.

## Local file review

The opt-in local terminal reviewer uses the file change `item/started` and `item/fileChange/requestApproval` messages documented by the [App Server API](https://developers.openai.com/codex/app-server/#approvals). It associates the request with its full proposed changes and the active thread and turn. The preview is complete and escaped; if it is too large or involves ambiguous paths, a move, delete, or persistent grant, the request is cancelled. A locally entered matching review code can issue a single `accept` decision for an ordinary workspace file addition or update. The bridge checks the paths again before accepting. A pending review is cleared on resolution or completion, and stopping or waiting 60 seconds cancels it. Messaging adapter output contains status only; it has no command for accepting approval requests.

The real App Server requested approval when asked to add a harmless test file in a temporary directory with a read-only sandbox. The smoke probe cancelled the request through the local review path. The file was not created. Command, network and persistent permission requests retain the existing denial behavior.

The supervised Telegram conversation now relays fixed approval notifications during an active turn. The optional local file reviewer produces pending and decision statuses; denied requests produce a category-specific status. The tests verify the notification recipient, absence of the raw request content and rejection when connection rights change. A separate actual Codex test triggered a file approval in a disposable workspace and cancelled it locally. With mocked Telegram HTTP, the pending and cancellation notices were delivered and the proposed file was absent. Live Telegram delivery remains to be verified by the operator.

## Persistent state validation

An initial live test found that a thread opened and closed without sending a turn could not be resumed after restarting App Server. Codex may defer writing the thread to persistent session storage until the first turn. The local state now binds a newly created thread when it marks the first turn pending. Both consecutive empty-session launches and restart after a completed turn succeeded in the corrected live tests.

The persistent smoke test reopens SQLite and App Server, verifies the same thread ID, resubmits the previous synthetic message ID and confirms that no second turn is started. A new message recalls the original phrase. The test then interrupts a live turn.

Message IDs are committed before dispatch. If the bridge crashes, a consumed message may need a fresh deliberate request, and a pending turn blocks automatic resumption until its outcome can be inspected locally. A storage failure stops the session. The state file contains binding metadata, IDs and a pending flag, and has owner-only permissions. This is local mock state without application-level encryption.

## Remaining work

The [Telegram integration evaluation](TELEGRAM.md) identifies profile Chat Automation as the selected candidate, records the live fixed-response and supervised single-request tests, and describes the new supervised multi-turn mode. The reviewed modes use fresh message challenges, an ephemeral read-only thread and local confirmations before model processing and sending the exact answer. Before adding a continuous transport, review content disclosure and the enabled Codex tools, and address consent and data protection for the actual integration. The Codex command sandbox governs its sandboxed command execution. A read-only filesystem policy alone does not prevent disclosure of readable data through an assistant message or an already configured external tool.

The installed CLI schemas and the corresponding official documentation are the compatibility baseline. Re-run the tests and smoke test when upgrading the CLI. Keep authentication in the existing Codex configuration and keep the App Server connection local.

A first supervised live request reached the bot with its matching random challenge, but the strict message parser returned a generic rejection. The precise field or timestamp responsible was not available in the initial diagnostic. The nonce-bound mode was changed to use the unique challenge and monotonic deadline for freshness and tolerate documented link-preview/effect metadata. The tests at that stage covered clock skew, harmless metadata and rejection of forwarded/replied messages. The later text transport change removed the formatting and content metadata whitelist.

The subsequent operator test passed message normalization, but the original update was absent from the repeat poll before model dispatch. The revalidation now relies on the already captured direct request, checks a repeated update for consistency if present, and verifies current connection rights and observed connection, edit and deletion events. Regression tests simulate delivery of the original update only once followed by empty polls and still require explicit local input and output confirmation. No live model dispatch occurred in the failed operator attempt. After this correction the operator confirmed a successful live supervised user-text exchange.

The multi-turn mode was then added on the same ephemeral Codex thread with local review of each incoming request and outgoing answer. Synthetic tests validate that follow-up requests remain bound to the initial chat and connection and stop on observed revocation. A real App Server model answered two prompts with the same remembered synthetic phrase, while keeping the thread ID unchanged. The operator confirmed that the live Telegram multi-turn test succeeded.

Follow-up requests initially accepted the explicit `/prompt` command from the already bound private chat and ignored prior updates and unrelated operators. The active-turn monitor recognized the bound operator's `/stop` control and observed revocation; it did not dispatch model prompts. An actual Codex turn was interrupted in the local test after a synthetic stop event. The operator then confirmed the command-based Telegram interface worked. The revised interface accepts ordinary private text after binding the chat and keeps `/stop`, `/status` and `/quit` as reserved controls. A stop now preserves an idle thread after the terminal notification rather than closing the conversation. The local live probe verified that the same ephemeral thread remembered a synthetic phrase after interruption. The revised plain-text and turn-only stop behavior awaits a live Telegram test.

## Persistent chat pairing

The reviewed client now stores the bot, account, connection, private chat and operator identifiers and the last handled message ID in a Fernet-encrypted, owner-only file, with the key stored separately. A one-time local pairing challenge is needed when no binding exists, or when the operator explicitly requests replacement. At subsequent launches the verified binding authorizes reviews only from the same chat; old queued updates are acknowledged and ignored before the session is ready. The watermark is saved before model dispatch. The token and message content are not persisted by the bridge. A two-launch test with synthetic Telegram results verified that the second launch reused the encrypted binding and accepted a normal direct request without a challenge. The operator confirmed the live saved pairing worked.

## Dialogue test

The bounded `--dialog-test` mode verifies automatic polling and replies with startup consent only. It accepts a small set of synthetic questions, sends locally defined prompts to Codex, and relays only exact expected replies. Tests verify two automatic replies with just one console consent, no model dispatch for unknown remote text, rejection of unexpected model output, and rejection of a non-empty workspace. An actual local Codex session returned `4` for the arithmetic fixture and the mocked Telegram transport verified the reply, with any per-turn console input treated as a test failure. The existing session binding, expiry, stop controls and approval policy remain in effect. The operator confirmed the live dialogue test worked.

## Free-text dialogue and workspace isolation

The installed CLI's generated `ThreadStartParams` schema supports an explicit empty `environments` selection and named permissions profiles. A trial configuration using a named profile with minimal runtime read access, workspace-only reads and network disabled was listed as allowed by `permissionProfile/list`. Creating that thread failed while the sandbox helper was loading environment instructions. The local Linux sandbox reported `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`. A direct local sandbox probe reported the same error. The bridge did not change the sandbox to work around it. See the [App Server API](https://developers.openai.com/codex/app-server/) and [configuration reference](https://developers.openai.com/codex/config-reference).

The actual App Server successfully created an ephemeral thread with an empty environment list, `readOnly` sandbox, network disabled, `on-request` approval policy and user reviewer. The probe confirmed that an empty MCP configuration table alone leaves inherited entries enabled. Disabling them individually for the child process and checking the effective configuration and thread MCP inventory produced no available tools or resources. The `--chat` mode implements these checks before accepting free-text messages. It disables local execution, apps, plugins, hosted search, hooks and memories, with normal authentication and model selection inherited. A real model answered two free-text prompts, with the second answer recalling the first. The complete conversation path with actual Codex, an encrypted synthetic binding and mocked Telegram API delivered both answers after a single startup consent, with no per-turn terminal input. The automated tests verify the automatic two-turn flow and refuse inconsistent environment selection, exposed MCP tools or enabled web search. Live Telegram delivery for this mode remains to be verified by the operator. File and command tasks continue to use the locally reviewed path pending workspace sandbox validation.

The operator subsequently confirmed five replies in the live free-text mode, followed by a connection-filter restoration warning during cleanup. The configured limit was five completed replies. The underlying Telegram error was unavailable because the original transport diagnostic was generic. Cleanup now requests at most one queued update, retries transient transport and 5xx failures, and reports a sanitized HTTP or API error code when available. Polling retries the same update request without repeating outgoing messages. Normal limit completion prints the number of delivered replies. Live verification of the cleanup change remains pending.

## Native workspace sandbox and approvals

Kernel audit records showed the Ubuntu AppArmor `unprivileged_userns` profile denying `net_admin` to `/usr/bin/bwrap`. After the operator installed and loaded Ubuntu's packaged `bwrap-userns-restrict` profile, `codex sandbox -- /bin/true` succeeded with CLI 0.178.0. With this binary, passing `linux` after `sandbox` attempts to execute a program named `linux`. See the [Codex sandbox documentation](https://learn.chatgpt.com/docs/sandboxing).

A local named-profile probe read a synthetic file in the selected workspace and could not read a sibling file. The configuration grants access to the minimal runtime, the selected workspace and the resolved Codex executable, with command networking disabled. The actual App Server confirmed the active profile and successfully read a workspace fixture. In a separate real App Server test with mocked Telegram transport, it requested approval for adding `approval-test.txt`. The bridge sent the full preview, accepted a fresh `/approve CODE` from the paired scope and verified that Codex created the expected file. The deterministic tests also cover rejection, stale and foreign approvals, and rejecting a profile or environment that fails startup checks. Sandbox and command escalation restrictions remain active. The experimental file snapshot tool was removed in favor of Codex's own filesystem tools.

## Workspace-write mode

The operator reported that ordinary file creation and `mkdir` were rejected in
the initial read-only `--agent` mode. A direct probe reproduced the read-only
filesystem errors. The default named profile now permits writes inside the
selected workspace while retaining command network denial, minimal runtime
reads and read-only protection for `.git`, `.agents`, `.codex`, and `.aws`.
The effective App Server response is `workspaceWrite` with no extra writable
roots and both additional temporary-directory write roots excluded. The
previous read-only behavior remains available via `--agent --read-only`.

Direct sandbox tests confirmed successful `touch` and `mkdir` in the workspace,
denied reads and writes outside the workspace, and denied writes to protected
metadata. Actual Codex created a file with the expected content and a directory
using routine commands, then reported their names from `ls`. A complete
conversation with actual Codex and mocked Telegram transport verified the same
behavior with only startup consent and a single automatic outgoing reply. The
automated tests confirm both profile variants and reject extra writable roots at startup.
See the [Codex permission profiles documentation](https://learn.chatgpt.com/docs/permissions).

## Text transport and media handling

The operator reported a formatting rejection when sending a request containing
a repository reference. The original whitelist accepted ordinary URL entities
but rejected other kinds of entities, including rich text links. That whitelist
and the message metadata whitelist were removed. The current parser checks the
direct human sender and delivery scope, then extracts the visible `text` field
without interpreting its formatting or nested metadata. Text whitespace and
valid Unicode are retained when dispatching a prompt. Edited and automated
messages continue to be excluded.

During idle polling, a message without text receives a fixed unsupported media
reply and does not start a Codex turn. The saved message watermark advances,
and the session continues. Tests verify that decorated text reaches the prompt
unchanged, media receives the fixed reply and does not use a model turn, and
hidden link metadata and captions do not become model input. A complete
conversation with actual Codex and mocked Telegram transport delivered an
unsupported-media reply followed by the expected visible URL from a formatted
text request. The text transport tests remain part of the current suite.

## Four interface improvements

- Markdown output is converted to Telegram's supported text entities. Tests cover Unicode offsets, headings, lists, links, code, tables and the exact outgoing payload. A real Codex Markdown response was processed through the full mocked Telegram path and produced the expected bold and preformatted entities.
- A denial report includes the available command and why Codex requested approval. The test with actual Codex and networking disabled triggered a request for `git clone --depth 1` of a public GitHub fixture, reported the requested command and the sandbox DNS restriction, and cancelled the request. Common credential forms are sanitized and details are sent only for the matching active turn.
- The network mode uses an opt-in exact list of supported public development hosts through Codex's network proxy. `limited` proxy mode returned HTTP 403 for Git's smart HTTP exchange. With the verified proxy profile and the selected GitHub host, ordinary Git clone succeeded in the sandbox. Access to an unlisted destination failed. The complete actual-Codex conversation with mocked Telegram transport also cloned the public fixture. Wildcards and unverified or broader network profiles are rejected. This is scoped networking with the original approval restrictions. See the [permission profile documentation](https://learn.chatgpt.com/docs/permissions).
- The `sendChatAction` typing indicator is refreshed during active turns and stops when the turn ends or waits for review. Tests verify refreshes, interruption, scope and optional API failure. Actual Codex with mocked Telegram emitted typing updates before both a formatted reply and a declined command request. See the [Bot API reference](https://core.telegram.org/bots/api#sendchataction).

The operator subsequently confirmed the updated bridge worked in the dedicated Telegram chat on 2026-12-22, following the four interface improvements.

## Conversation lifecycle

The installed `thread/resume` schema supports the named permission profile and
explicit runtime workspace roots. A real App Server reopened a persistent
workspace thread after restart and recalled a synthetic phrase. The complete
mocked-Telegram path then saved the thread in the encrypted binding, resumed it
in a later process, returned `/status` without a model turn, and processed
`/new` to create a fresh thread that did not remember the previous synthetic
phrase. Both the exact workspace and permission scope are verified at resume.
Another real restart verified the same persistent thread with the scoped
GitHub network proxy selected.
One live probe returned `auto_review` as the default reviewer for a new nested
workspace. The scoped client now explicitly requests `on-request` and the user
reviewer on start and resume and verifies the effective policy. The existing
encrypted binding format remains readable. Tests cover scope mismatch,
unconfirmed prior turns, local reset, time limits, and status and new-dialogue
controls during a running turn. The operator confirmed successful live
verification of the session lifecycle in Telegram on 2026-12-23.
See the [App Server API](https://developers.openai.com/codex/app-server/).


## Message delivery reliability

The automated suite verifies that the active session inbox retains multiple
new prompts, filters replayed updates, advances the polling offset, keeps
earlier queued prompts after a later status command advances the saved message
watermark, and rejects overflow. A complete conversation using the fake Codex
App Server interrupts a held turn with `/stop`, discards the queued prompts,
and processes a subsequent request. Long final model items reach the Telegram
layer beyond the previous 4000-character rendering limit. Formatting tests
cover split Unicode text and code spans, rebasing each part's UTF-16 entities
without losing visible text, and stopping delivery when a chunk fails.
Metadata-read tests simulate a recoverable network failure, while session
tests verify completion, expiry, explicit quit and error notifications. These
tests use a synthetic Telegram transport. The operator confirmed that the
updated bridge works in the live Telegram chat on 2026-12-23. Detailed outage
recovery verification was performed with synthetic Telegram responses.

The local suite passes 105 tests. Codex App Server configuration, sandbox
profiles, and approval handling are retained.


## Pinned status panel

The installed Codex schema exposes the effective model on thread start and
resume, `thread/tokenUsage/updated` with the last token usage and model context
window, and the account rate-limit read and update notification. A real App
Server launched in an isolated temporary workspace returned a model identifier
and a weekly quota window through the read-only account metadata request,
without performing a model turn. The panel displays actual reported windows
and leaves unavailable fields blank until telemetry arrives.

The fake App Server and synthetic Telegram transport exercise panel creation,
pinning, `/start` refresh, context updates during a running turn, interruption
with `/quit`, exact-message unpinning and closed-state editing. The tests also
cover saved panel recovery, pin and unpin failures, cancellation while idle,
ignoring only the bot's own status-message edits, and a delayed rate-limit
response. The complete local suite passes 113 tests. Live Telegram pin and
unpin delivery remain for the operator to confirm.


## One-time command approvals

Workspace agent command approval requests are now relayed to the paired
Telegram chat. The bridge shows the complete escaped command context, checks
the active thread, turn and working directory, and waits for a fresh operator
decision after the preview. It returns `accept` for one execution, `decline`
for refusal where the server supports it, and `cancel` on interruption or
timeout. The existing per-request review code, 60-second timeout and identity
checks are shared with file review. Persistent policy amendments and
session-wide approval decisions are not used. See the
[App Server approval protocol](https://developers.openai.com/codex/app-server/#approvals).

A real Codex workspace agent in a disposable directory attempted `git init`,
requested native approval for the protected Git metadata, received a one-time
decision through synthetic Telegram transport, and created `.git/HEAD`.
The turn completed and returned to idle. The synthetic reviewer approved only
the expected `git init` command in that exact temporary directory. No real
Telegram token or chat was used by this probe.

The local suite passes 116 tests. New coverage checks the complete command
preview, rejection of incomplete previews, decision freshness, unrelated
senders and codes, approve and deny protocol decisions, cancellation with
`/stop`, and review timeout. Live Telegram command approval delivery remains
for the operator to verify.


## Inline approval controls

The operator selected approval caching until the end of the current Codex
session. The initial implementation offered the session button only when the
server explicitly advertised `acceptForSession`. The real `git init` request
advertised `accept`, a persistent execpolicy amendment and `cancel`, so that
condition hid the button.

The bridge now keeps session approvals in memory for the exact command, cwd,
environment and permission scope. It sends a native one-time `accept` for each
matching request. Changed permissions, a mandatory fresh human request or a
different command require another decision. Closing the bridge, failure,
starting a new dialogue or restarting the process clears session approvals.
The proposed persistent execpolicy amendment is not applied.

Command approval cards show the command as a Bash code block, the working
directory in monospace and the reason separately. Internal JSON remains
available to the validation logic. Inline callback data carries the opaque
review identifier, so no manual code entry is required.

The 122-test suite passes. Fake App Server and Telegram transport tests cover
button approval, refusal and session remembering, file buttons, removal of
resolved keyboards, UTF-16 command entity contents, callback scope and
freshness, refusal priority, exact command reuse, changed permission scope,
clearing approvals on close, and rejection of session decisions for file
requests. The existing text decision tests continue to pass. Actual Telegram
callback delivery and button rendering remain for the operator to verify.


A second real-Codex probe exercised the session button through a synthetic
Telegram callback. The native git-init request omitted the session decision
from its advertised options. The updated bridge showed the session button,
accepted the callback from the bound operator, sent native one-time approval,
created the temporary repository and retained one in-memory session approval.
The model returned to idle. The temporary workspace was removed after the
probe, and no real Telegram chat or token was used.


## Project launcher and system keyring

The operator's desktop already had GNOME Keyring registered as
`org.freedesktop.secrets` and the libsecret PyGObject bindings installed.
The launcher uses those bindings directly. A real keyring store and lookup
round trip succeeded with a unique synthetic credential; the synthetic item
was removed immediately afterward. No operator bot token was used by that
probe.

The installer created `~/.local/bin/codex-tg` as a symlink to this checkout.
Reinstallation is idempotent and help works through the installed command.
The launcher defaults to the current workspace and persistent agent mode,
retains separate project conversation records, and restores each project's
model and permission choices. An explicit model selection reaches the native
thread-start or thread-resume request.

The local suite passes 129 tests. New coverage checks current-directory
launch, saved settings, token replacement, metadata validation before storage,
sanitized native keyring errors, migration of legacy binding data, preservation
of multiple project records, and the complete fake App Server lifecycle when
switching projects and resuming a selected thread with a different model.
Live startup with the operator's token remains for the operator to verify.


## Unlimited session mode

The explicit `--unlimited` workspace-agent option uses no bridge session
deadline or total-reply limit. It also removes the bridge's per-turn completion
wait timeout in that mode, while request approval expiry and transport
timeouts retain their existing behavior.

The suite passes 132 tests. The unlimited integration test runs the fake
App Server for 55 completed turns, verifies unlimited status output, and ends
through the operator's `/quit` command with normal status-panel cleanup and
a cleared persistent pending-turn marker. CLI tests reject conflicting time
and reply limits. These are deterministic functional checks; no multi-day
uptime test was performed.
