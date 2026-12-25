# Telegram integration evaluation

Reviewed on 2026-12-21. The current implementation includes an offline Chat Automation adapter driven by synthetic updates. This evaluation records technical options and the applicable platform constraints before enabling a real integration.

## Options

| Interface | Fit for the proposed agent account | Assessment |
| --- | --- | --- |
| Telegram profile Chat Automation (connected business bot) | A regular dedicated account can delegate replies in selected chats to a connected bot. | Preferred candidate. Telegram documented availability to ordinary profiles in its May 2026 update. |
| Bot API with a standalone bot account | A separate bot identity in a private conversation. | Simpler transport, but different from the intended regular-account experience. |
| Telegram client API / TDLib | A custom full Telegram client operating a user account. | More complex access and account lifecycle to manage. The client API requires compliance with the client terms, including restrictions on AI use. |

Telegram introduced profile [Chat Automation in May 2026](https://telegram.org/blog/ai-bot-revolution-11-new-features), extending the functionality initially offered through [Telegram Business](https://telegram.org/blog/telegram-business). The [connected business bot documentation](https://core.telegram.org/api/bots/connected-business-bots) describes scoped recipients, rights, connection changes and messages attributed to a connected bot. This provides an official technical route that comes closest to the desired experience without implementing an entire Telegram client.

The [Bot FAQ](https://core.telegram.org/bots/faq) documents standalone bot accounts and their update delivery. [TDLib](https://core.telegram.org/tdlib/) is Telegram's full asynchronous client library with local storage and network handling. Both are technically viable, subject to their own terms.

## Platform terms

- Telegram's [content licensing terms](https://telegram.org/tos/content-licensing) restrict using platform data for developing or deploying AI. They describe possible exceptions contingent on individual, explicit, informed and ongoing consent for the specific content and context. Consent from one chat cannot be reused for another.
- The [client API terms](https://core.telegram.org/api/terms), particularly sections 1 and 2, incorporate these restrictions, require user knowledge and consent for actions on their behalf, and require an application-specific API ID and transparent branding.
- The [Bot Developer Terms](https://telegram.org/tos/bot-developers), sections 4.1–4.4, allow handling voluntarily submitted data with clear notice and individual, active, revocable consent, subject to the other terms. They also require data minimization, deletion when appropriate and encryption of user data at rest. Section 5.4 specifically addresses bots managing private chats on an account's behalf and requires authorization before sharing the applicable content with third-party services.

Telegram's public documentation explicitly describes AI assistants as a connected-bot use case. That establishes technical support, but does not by itself resolve the content licensing conditions for this project's particular forwarding of prompts to Codex. The specific content, processing by the configured model provider, consent and handling of local files and output must be addressed before using a real account.

### Conditions for a dedicated personal chat

The published terms support a narrowly scoped, explicitly authorized assistant use case. Section 4.3 of the [Bot Developer Terms](https://telegram.org/tos/bot-developers) provides for processing information voluntarily submitted to a bot with informed, revocable consent. Section 5.4 also requires authorization for disclosure of business-message content to third-party services. The [content licensing terms](https://telegram.org/tos/content-licensing) separately describe conditional exceptions to its AI restrictions. These provisions do not establish unconditional permission for every implementation.

For this project, the intended scope is content deliberately submitted by the operator to the dedicated agent account after both participants have agreed to the specific chat and processing by the local bridge and OpenAI. The consent notice must explain model processing, what is stored and how consent can be withdrawn. Existing conversations, messages from other people, and data whose use is outside that scope are excluded. The real integration must also meet the bot terms' applicable privacy, deletion and encryption requirements.

The [Codex plan documentation](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan) and [data controls documentation](https://help.openai.com/en/articles/7730893-data-controls-in-chatgpt) establish that the account's model-training preference applies to Codex. For a personal ChatGPT account, the operator must verify that the model-improvement setting is disabled before an authorized Telegram message is relayed. Managed Business, Enterprise and Edu workspaces do not use customer content for model training by default. Local execution can still send task context to OpenAI, and disabling model improvement does not delete saved conversations. Account-specific retention and deletion behavior must be included in the disclosure design.

The installed App Server's account-read operation confirms a ChatGPT login and exposes the plan type, but the generated protocol contains no operation for reading the model-training preference. That particular preference needs confirmation in ChatGPT's Data Controls by the account owner. A successful local model smoke test does not establish that the preference is disabled.

## Proposed scope for a future integration

The candidate is a dedicated regular account with profile Chat Automation, with a single explicitly authorized operator and a single private chat. The original evaluation proposed rejecting forwarded and quoted messages. The current text transport validates the sender, private-chat scope, connection and freshness, then extracts only the visible text. Relayed data remains covered by the scoped consent. The client handles revocation and connection changes and keeps tool execution and approval decisions under the Codex policy. Local session identifiers and Telegram credentials stay local.

The current state database is for synthetic mock data only. It is access-restricted on the filesystem but does not provide application-level encryption, data deletion policies, or a consent record suitable for a real Telegram deployment.

No Telegram API credentials, accounts or messages were accessed for this evaluation. A real integration still requires a deliberate decision to authorize the particular account and chat after the conditions above have been addressed.

## Offline adapter implementation

`chat_automation.py` implements `ChatAutomationMock` using the connection and message fields documented by the [Bot API](https://core.telegram.org/bots/api#businessconnection). Its input consists exclusively of synthetic fixtures supplied by the local test harness. The adapter has no network connection or outbound Telegram sender.

The local harness supplies a connection snapshot, a fixed account, connection, private chat and operator scope, explicit consent from both simulated participants, and a consent deadline. Incoming updates cannot grant consent. A connection change or removal of content invalidates the simulated session and discards local previews. Local revocation interrupts its active turn and closes the bridge. Consent is also rechecked inside the bridge's dispatch lock, so a queued request cannot start after revocation.

The adapter accepts new text `business_message` updates matching the configured scope. It extracts `text` regardless of formatting and other content metadata. The sender and delivery checks reject edited, automated, mismatched and stale updates. The bridge applies its existing explicit-command, duplicate, sandbox and approval restrictions. Responses become local plain-text previews. The offline adapter ignores messages without text.

Expiration suppresses new previews and incoming commands and closes the mock session when the next update is processed. A real transport would need an independent expiry/revocation monitor, verified connection state from Telegram, a production consent and data-protection design, and appropriate controls for disclosure of assistant output. The synthetic consent flags are fixtures for exercising authorization logic, not evidence of actual participant consent.

### Validation

From the project directory:

```sh
python3 -B -m unittest discover -s tests -v
python3 -B smoke.py
```

The automated tests use a fake App Server. The live smoke test uses only synthetic input and the actual local Codex App Server, confirming that a valid fixture reaches the agent and an assistant response appears locally. A subsequent synthetic connection-change update closes the session and clears previews. Real Telegram transport, actual Telegram consent and positive local approval remain untested.

## Preparing the dedicated account

For a dedicated agent account, the profile automation route uses these local setup steps:

1. Create a separate bot with [BotFather](https://t.me/BotFather) and enable its Secretary Mode, as named in the current [Business Bots guide](https://core.telegram.org/bots/features#business-bots).
2. Verify its capability using the local checker below. Paste the token into the hidden terminal prompt. The checker performs only the Bot API `getMe` metadata request, reports the bot username and business capability, and does not store or print the token or read chat messages.
3. In the dedicated agent account, open Settings → Chat Automation and select the bot. Restrict its chat scope to the one private operator conversation and grant the reply capability. Confirm that the chat and authorization conditions described above are satisfied before using real content.

From the project directory:

```sh
python3 -B check_telegram_bot.py
```

The expected capability result is `Chat Automation capability: enabled.` The checker verifies the bot capability rather than a live profile connection. See the [Bot API getMe documentation](https://core.telegram.org/bots/api#getme) and [profile Chat Automation announcement](https://telegram.org/blog/ai-bot-revolution-11-new-features).

After connecting the newly dedicated bot to the agent profile, check its current connection metadata:

```sh
python3 -B check_telegram_bot.py --connection
```

The optional mode performs a single short `getUpdates` request constrained to `business_connection` notifications, then checks the most recent connection for the single account owner via `getBusinessConnection`. It sets the bot's allowed update types to connection notifications for this diagnostic. Telegram may return already queued updates of other types; their payloads are ignored and never displayed, saved, or relayed. No update offset is sent, so queued updates are left unacknowledged. The check reports whether the connection is active, reply permission is enabled, and any extra permissions are present. It does not inspect the selected recipient chat list, which must be confirmed in the account's Chat Automation settings. This is a one-time check designed for the fresh dedicated bot, independent of the Codex bridge. See [getUpdates](https://core.telegram.org/bots/api#getupdates) and [getBusinessConnection](https://core.telegram.org/bots/api#getbusinessconnection).

If the connection notification is absent, use a deliberate synthetic-message probe instead:

```sh
python3 -B check_telegram_bot.py --test-message
```

The checker temporarily subscribes to connection and business-message updates on the newly dedicated bot, then displays a random test phrase. Send this exact phrase from the operator account to the agent's selected private profile chat and press Enter in the terminal. The checker uses only the matching synthetic message's connection metadata to verify the current connection. It checks for a direct, incoming private business message and rejects direct bot messages, forwarded or replied messages, and ambiguous connections. It performs a bounded check, leaves updates unacknowledged and restores the connection-only filter afterward. Other messages are ignored and no content is saved or sent to Codex. A configured webhook is left untouched.

## Explicit fixed-response round trip

After the synthetic-message check confirms an active profile connection with reply permission and no extra rights, a one-time Codex round-trip check is available:

```sh
python3 -B check_telegram_bot.py --codex-test
```

Send the displayed random test phrase to the dedicated profile chat as before. After verifying the incoming message and connection, the checker starts actual Codex in a disposable local directory under the same read-only sandbox and manual approval constraints as the mock bridge. The model receives a fixed synthetic prompt asking for `CODEX BRIDGE OK`. The incoming Telegram content, connection identifiers and bot token are excluded from the model input. The checker requires the exact completed assistant response.

Type `SEND` in the local terminal to authorize that single fixed reply to the verified incoming private chat. The checker rechecks connection metadata and permissions before sending and verifies the returned Telegram message. The sending helper accepts only the fixed test text. It does not retry if the send outcome is uncertain. This is a one-shot diagnostic, not a continuous Telegram transport for arbitrary prompts or model-generated output.

The local model portion has been tested against the actual installed Codex CLI. The operator subsequently confirmed that the complete live round-trip test succeeded in the dedicated Telegram profile, including the fixed response from the agent account. The separate local file review UI is described in the README. A continuous transport with appropriate consent and output controls remains future work.

## Supervised single user request

The next local prototype mode accepts one directly and deliberately submitted text request under a fresh random challenge and a monotonic local deadline. Unlike the synthetic mock's timestamp window, the nonce-bound exchange does not compare the Telegram server's wall clock against the local machine's clock. It requires local confirmation of scoped consent before subscribing to updates, validates the matching private message and reply-only connection, and displays the exact prompt for a `RUN` decision. The request is sent only after the local confirmation and a fresh check for an active connection and observed changes or revocation. The initial prototype used a formatting whitelist, which has since been replaced by extraction of the visible text field.

The bridge uses an ephemeral Codex thread, confirmed by the App Server response, in the explicitly selected read-only workspace. Command, file and permission approval requests are denied in this mode. The operator reviews the completed bounded answer and separately enters `SEND` to authorize the one outgoing Telegram message. The recipient and connection come from the original verified incoming message. The code again checks that no observed connection change, edit or deletion invalidated the scope and that reply-only permissions remain in effect. A repeated original update is checked for consistency, but receipt of that update again is not required: a live test showed that subsequent polls did not return the initial event. The locally captured request remains immutable and requires explicit local review. Send failures are not retried. The update subscription is restored to connection metadata in the cleanup path.

Run the supervised test from the project directory with a disposable workspace:

```sh
workspace=$(mktemp -d)
python3 -B reviewed_telegram.py "$workspace"
```

This mode is a single operator-supervised exchange for non-sensitive test data. There is no background polling process or per-chat persistent bridge state. The ephemeral thread avoids the normal saved Codex thread listing; the model provider's processing and retention policies and the local environment's logging behavior still apply. The actual configured Codex tools and readable data must be considered when choosing a workspace and reviewing the answer.

The parser, local confirmations, connection and revocation checks, and exact outgoing payload have deterministic tests using synthetic Telegram results. The actual Codex CLI has confirmed ephemeral thread creation and response handling with a harmless synthetic prompt. The operator subsequently confirmed a successful live supervised user-text exchange after the queue-redelivery correction. Continuous messaging, independently enforced revocation/expiry during model execution, encrypted persistent state and a complete production consent/disclosure design remain future work.

## Supervised follow-up turns

The reviewed client now supports a bounded multi-turn local session using the same ephemeral Codex thread:

```sh
python3 -B reviewed_telegram.py "$workspace" --turns 3
```

The operator confirms scoped consent once for the session. With a saved pairing, all turns use ordinary new text messages in the same bound private chat, with a higher update ID than the previous request and a fresh message identifier. The legacy `/prompt TEXT` syntax also works. Separate `RUN` and `SEND` decisions are required for every turn. The saved verified connection, private chat and operator anchor requests; unrelated scopes are ignored, and duplicate/out-of-order requests or observed connection changes, edits or deletions are rejected. Checks cover updates seen while waiting for the next request as well as the separate checks before model processing and sending. The local operator can type `END` to finish; the authorized Telegram operator can send `/quit` to end the session or `/stop` to interrupt the current turn. On `/stop`, the conversation remains open once Codex has confirmed its terminal state and returned to idle. `/status` is a reserved control that displays idle status locally. During an already locally approved turn, bounded polling checks stop, quit and revocation events; other message content is ignored and cannot start another turn. The session permits up to five completed reviewed replies and consent expires no later than 15 minutes after startup. The thread remains ephemeral, with approval requests denied by default. The opt-in local file reviewer allows individual eligible file changes as described below.

Automated tests confirm that multiple reviewed requests reuse one ephemeral thread, that each answer is independently approved, and that mismatched follow-up scope and observed revocation stop dispatch. A live local Codex test confirmed recall of a synthetic phrase across two turns in the same ephemeral thread, and the operator subsequently confirmed that the supervised multi-turn and command-based Telegram session worked. The updated stop behavior has been tested with a synthetic Telegram `/stop` update against an actual running Codex turn: the thread returned to idle and remembered the original phrase on the next turn. The plain-text and turn-only stop controls await live Telegram operator testing.

## Saved one-time chat pairing

The reviewed client now saves the locally authorized chat scope across process restarts. On its first run, after local consent, it displays a one-time `CODEX PAIR` challenge. The operator sends exactly that text to the dedicated profile and confirms `PAIR` in the trusted terminal after verification. The pairing records the stable bot identity, profile owner, business connection, private chat, operator and last message identifier. The pairing challenge is not model input.

The record is encrypted and authenticated with [Fernet](https://cryptography.io/en/latest/fernet/). The binding file lives in `~/.local/state/codex-telegram-bridge/` (or `XDG_STATE_HOME`), and its separate key in `~/.config/codex-telegram-bridge/` (or `XDG_CONFIG_HOME`). Both directories are private, files are owner-only, and a lock prevents concurrent local sessions. The token and message text are not persisted. A missing key, invalid record or wrong account fails closed. The feature requires `cryptography` from `requirements.txt`.

At later launches, the local client verifies the bot and the current reply-only connection against this binding. No pairing challenge is required. After the operator's scoped consent, a bounded startup drain acknowledges and ignores old pending bot updates before accepting new messages. This affects the dedicated bot's delivery queue, not the underlying Telegram conversation. The saved message watermark is updated before dispatch, and lower or equal message identifiers are excluded from future reviews. The message and connection identifiers are kept encrypted at rest; the ephemeral model thread and local review continue to follow the same constraints.

The `--pair` option is a deliberate local request to replace the saved binding. The previous binding is retained until a fresh pairing challenge and local confirmation succeed. Tests cover encryption, private files, exclusive use, incorrect identities, stale messages, startup queue handling and reuse of the saved chat across launches. The operator subsequently confirmed the live one-time pairing worked.

## Approval notifications

The supervised conversation now sends fixed Russian-language approval statuses to the verified private chat during model execution. Requests for commands, expanded permissions and file changes without an eligible local review are denied and reported. With `--review-file-changes`, an eligible file addition or update in the selected workspace can wait for a local review. Telegram receives a pending notification followed by the decision or resolution status. The full preview and short-lived review code appear only in the terminal. An authorized Telegram `/stop` can interrupt the turn and cancel a pending review. Local review expires after 60 seconds.

Each notification rechecks the reply-only connection and uses the original verified chat scope. The payload is selected from fixed strings and contains no approval parameters, file paths, diffs, command arguments or review codes. Normal model input and output still require the local `RUN` and `SEND` decisions. The default deny behavior and the Codex sandbox are preserved. Tests use synthetic Telegram API responses, and a real Codex file-approval request in a disposable workspace produced the pending and cancelled notifications with mocked Telegram transport. Live delivery on the dedicated account awaits operator verification.

## Dialogue test without per-message confirmation

The optional `--dialog-test` mode exercises automatic reception and reply delivery for fixed synthetic questions in an empty workspace. The operator confirms consent once and the client verifies or establishes the same private-chat binding. After startup, polling runs until expiry, `/quit`, or the configured reply limit. A supported question selects a fixed local test prompt and an exact expected Codex reply. Unknown text receives a fixed help message and never becomes model input. Unexpected model output is rejected. Before each reply, the existing connection, message and deadline checks run. This mode requires default approval denial and excludes local file-review mode. The operator confirmed the live dialogue test worked.

## Free-text dialogue

`--chat` accepts ordinary free-text prompts using the same paired private chat, startup consent, expiry and reply limit as the dialogue test. The mode uses an empty workspace and an ephemeral App Server thread with `environments: []`, a read-only sandbox and explicit `on-request` approval policy with user review. Its child-process configuration disables connected apps, plugins, browser and computer tools, shell tools, web search, hooks, and memory use and generation. An initial configuration-only App Server connection discovers inherited MCP server names. The model session starts with those servers disabled and verifies the effective settings and absence of MCP tools and resources. No global user configuration is edited.

The model receives the actual incoming prompt and its existing conversation context. The same scope, freshness, connection, stop and deadline checks apply before dispatch and reply delivery. The operator confirmed five live replies at the configured turn limit. The terminal now reports normal completion separately from filter restoration, and transient Telegram polling failures are retried without retrying message delivery.

## Native workspace agent

`--agent` uses the ordinary App Server turn, file and command interfaces in an explicitly selected local workspace. The default profile allows sandboxed writes inside the workspace and read-only access to the minimal runtime and protected workspace metadata. Command networking is disabled by default, with an opt-in proxy for selected public development hosts. External tools remain disabled. The child process keeps `on-request` approvals with the user reviewer. The bridge verifies the effective profile, local environment, absence of extra writable roots, and MCP inventory at startup. Telegram prompts and final answers flow automatically after local consent. The `--agent --read-only` variant retains the previous file-review workflow.

The operator can create, edit, move and delete ordinary workspace files within the write sandbox. If Codex requests approval for an eligible addition or update, the bridge shows the complete preview and a one-time code to the operator in Telegram. A decision must come from the same paired operator after the preview message. `/approve CODE` forwards `accept` for that particular Codex request, and `/deny CODE` forwards cancellation. Both are scoped to that request and expire after 60 seconds. Command approvals now use the one-time Telegram workflow described below. Broad grants and file-change approval requests involving outside-workspace changes, protected metadata, deletes, moves or incomplete previews are denied. A simulated Telegram transport verified the positive file approval with the actual CLI in read-only mode. Live Telegram file approvals remain to be verified on the dedicated account.

## Text and unsupported media

The live bridge uses the same sender and delivery validation for text and non-text messages. It forwards the visible `text` field without parsing entities, reply metadata, quoted content metadata, hidden hyperlink targets or attachments. Reserved session and approval controls still use their explicit text commands from the paired operator, excluding forwarded controls. Edited updates and observed revocation retain the existing checks. A message containing no text receives a fixed message that media is unsupported while the session is waiting for input. This message updates the saved watermark and consumes no Codex turn. No media or caption is sent to Codex, and the bridge never downloads attachments.

## Formatted responses, denial reports and network access

The bridge maps Markdown responses to plain text and native Telegram `MessageEntity` ranges using UTF-16 offsets. Headings, lists, emphasis, HTTP(S) links and code are rendered without interpreting arbitrary HTML from the model. Link previews are disabled and the reply check compares Telegram's returned visible text. The fixed approval messages and media responses remain plain text.

Command and permission denial notices include the bounded command, reason, network destination and requested permission categories when the App Server supplies them for the current thread and turn. Common credential forms are redacted. The notice identifies the bridge's denial policy separately from the agent's explanatory reason. The actual Codex approval path was verified with a harmless public repository request under the default offline profile.

`--network-host HOST` opts into Codex's native network proxy for a locally selected public development host. Repeated flags specify exact destinations from the supported host list. Profile checks confirm that the proxy is on and the domain rules match the selection. Private-network binding, upstream proxy chaining, SOCKS and unrestricted Unix-socket or proxy listening options are disabled. Requests to expand those permissions are denied. A real App Server successfully cloned a public GitHub fixture and rejected an unlisted test destination.

While a monitored turn is in progress, the client uses the Bot API `sendChatAction` typing action scoped to the paired business connection and chat. It refreshes the action at most every 3.5 seconds after an initial delay. It suspends refreshes during a pending file review and stops at completion or interruption. A final message clears the indicator, and otherwise it expires within Telegram's normal lifetime. The status is optional and its API failure does not block the turn. See the [Bot API reference](https://core.telegram.org/bots/api#sendchataction).

## Resumable workspace conversations

`--agent --resume` explicitly opts into Codex's normal persistent history. The
encrypted chat binding records the thread identifier, resolved workspace,
read-only flag, allowed network hosts and pending-turn flag. Existing binding
files without conversation metadata remain readable. At each startup the
operator consents to the selected workspace and retained model context, and
the client verifies the same paired chat. Only its own saved thread identifier
can be resumed, and the App Server must confirm the same runtime workspace,
sandbox, user reviewer and local execution environment. A mismatched scope or
an unconfirmed previous turn prevents resume until the operator explicitly
starts a new conversation locally.

The reply and duration limits for workspace sessions default to 20 replies and
60 minutes and are configurable up to 50 replies and 120 minutes at launch.
`/status` sends the current state to the paired Telegram chat without a model
turn, including while a turn is active. `/new` replaces the selected thread in
the current authorization, waiting for the terminal event of any interrupted
turn before opening the new conversation. It preserves the authorization's
deadline, reply count and message watermark. The previous Codex thread remains
in its normal local history. `/status` also reports the current queue size. A prompt is marked pending in the binding before
model dispatch and cleared only after an observed terminal event. The bridge
keeps no transcript or bot token in this record.


## Message delivery reliability

Automatic sessions maintain a bounded in-memory inbox for the paired chat.
Polling uses Telegram update offsets, acknowledging observed updates as the
next poll advances. The inbox retains pending requests discovered in a poll
while Codex is busy or while a response is being delivered. The encrypted
binding retains the existing message watermark and pending-turn state; the
inbox itself is discarded at process exit. This allows queued requests to be
processed in order even when a later `/status` command has advanced the
watermark. `/stop`, `/new` and `/quit` take priority and clear waiting requests.
Messages received before a new launch are discarded by the existing startup
drain. Capacity is 50 pending messages, after which the session stops.

Final answer items have a rendering limit of 32,768 characters per item (the
existing last-three-item limit still applies). The bridge renders Markdown
before splitting the visible text at Unicode character boundaries, preferring
nearby line breaks, with at most 4096 UTF-16 units and 100 formatting entities
per outgoing message. Formatting spans crossing a boundary are rebased to the
new message. Each part is verified against the current session scope before
sending and its returned visible text is checked.

Transient network errors, server failures and rate limits on active-session
update polling get up to five attempts with exponential backoff; connection
metadata reads get up to three attempts.
Outgoing messages are attempted once because a transport failure can leave
delivery uncertain. A confirmed terminal model event is handled independently
from whether subsequent Telegram delivery succeeds. Session completion,
operator shutdown, expiry and processing failures produce a best-effort
notification to the same verified private chat. A revoked or changed
connection prevents notification delivery.


## Pinned status panel

In `--agent`, after startup consent and verified local thread startup, the
bridge sends a single status message and pins it using the business connection.
`/start` refreshes and re-pins that message; `/status` remains available for a
separate status reply. The existing session controls and approval decisions
continue to work. A pin failure is reported locally; the card continues to
update, and the operator can pin it manually or retry with `/start`.

The card displays the workspace, effective model, last reported token usage
relative to the model context window, reported quota windows and their reset
times, remaining local session time, completed replies, queue length and
whether the agent is busy or waiting for approval. Unsupported or absent
telemetry is presented as unavailable. The App Server's account quota read is
optional, with a five-second timeout; a late response is ignored without
affecting the conversation. Updates are coalesced and unchanged text is not
sent again. Status edits made by the bound bot on its own message are filtered
from the incoming-message change checks, with the original scope checks still
applied to other messages.

The panel identifier is stored in the encrypted binding before the pin
request, and only that exact message is unpinned during session cleanup.
The identifier is cleared after successful unpinning. The message is then
marked as closed. The local agent also attempts cleanup on Ctrl+C, SIGTERM
and SIGHUP after authorization. If forced process termination or a connection
failure prevents cleanup, a subsequent authorized launch with the same binding
reuses the saved message. No new business account permissions are required
by the bridge; live pin and unpin compatibility with the dedicated account
must be checked by the operator.


## One-time command approvals in Telegram

Workspace agent sessions relay native `item/commandExecution/requestApproval`
requests to the paired Telegram operator. The message shows the complete
escaped command, working directory, model-provided reason, additional
permissions and network context. It states that approval may permit execution
outside the sandbox. The command's working directory must resolve inside
the selected workspace and its preview must fit completely in the message.
Credential-containing or incomplete previews are cancelled and reported.

A fresh `/approve CODE` after publication sends the native `accept` decision
for that exact server request. `/deny CODE` sends `decline` where supported,
so Codex can continue responding, otherwise it sends `cancel`. The bridge
uses the server's advertised decisions. The code, bound chat and operator,
preview message identifier, active thread and turn are checked. Stale,
forwarded, unrelated and mismatched decisions cannot approve a request.
`/stop`, `/quit`, expiry and connection failure cancel the pending operation
or close its App Server process. One-time command approval follows the native
Codex approval mechanism. Startup sandbox configuration continues to apply to
ordinary command execution. Session caching can be selected explicitly with
the inline button described below; persistent policy amendments are not
selected.


## Approval buttons and command presentation

Approval requests now contain a native inline keyboard. The default actions
are **Разрешить один раз** and **Отклонить**. Command approvals additionally
offer **Разрешать в этой сессии** for ordinary command requests that allow
one-time acceptance. This records the exact command, cwd, kind, environment,
additional permissions and network approval context in memory. Matching later
requests from the same active thread receive the native `accept` response.
Changed permissions require a fresh decision. Closing the bridge, failure,
a new dialogue or process restart clears these records. Mandatory fresh human
decisions and file approvals retain one-time controls. No persistent execution
policy is written.

The installed Codex CLI advertised `accept`, a persistent execpolicy amendment,
and `cancel` for `git init`, with no `acceptForSession` option. Session
remembering in the bridge therefore sends only the advertised one-time decision
on each matching request. The operator's session choice does not apply the
proposed permanent rule.

Commands use a literal Telegram `pre` entity with Bash highlighting. The
working directory uses a `code` entity and the reason is shown separately.
The full internal JSON preview is retained for validation; the ordinary
command display uses human-readable labels.

The polling subscription includes `callback_query`. A callback is accepted
only from the authorized operator and chat, on the published message, with
the current internal code and a fresh update identifier. Telegram's optional
business connection and author fields must match when present. Callback
acknowledgements dismiss the Telegram progress indicator. The original
request is rechecked before a decision reaches Codex. Resolution, timeout,
interruption and cleanup remove the keyboard from that exact message.
Existing text decisions remain compatible with older clients.


## Project launcher and system credential storage

`install.sh` installs the `codex-tg` symlink in the user's executable directory.
The launcher uses the system Python, the existing reviewed-conversation entry
point, the current directory as workspace, and workspace agent and resume modes
by default. The optional workspace argument selects another local project.
The command-line model, filesystem mode, network hosts and session limits are
shown before local session consent. For an existing project, omitted settings
are restored from its saved conversation.

Token storage uses libsecret through PyGObject and the desktop Secret Service.
Only the application's schema and credential attributes are queried. Initial
entry and explicit replacement verify the bot before updating the secret.
A stored token is reused on subsequent launches. Native errors are converted
to fixed messages and each native operation has a 60-second cancellation
deadline. The system keyring may ask the operator to unlock it.
See the [libsecret store documentation](https://gnome.pages.gitlab.gnome.org/libsecret/func.password_store_sync.html).

The encrypted binding now retains a conversation map keyed by resolved workspace
path. The previous single-conversation field remains readable and is included
when saving a project's first map entry. Watermarks, account and operator scope,
the process lock, pending-turn checks and status-card ownership remain shared
by the dedicated chat. Resetting one project changes only its thread record.
Model selection is passed to the native thread-start or thread-resume request.


## Unlimited interactive workspace sessions

`codex-tg --unlimited` and `reviewed_telegram.py WORKSPACE --agent --resume
--unlimited` explicitly remove the bridge session duration and completed-reply
limits. The mode is available for the workspace agent and rejects simultaneous
`--turns` or `--minutes` options. Each launch selects it explicitly.

The session deadline is represented as absent. The receive loop, scope checks,
status messages, pinned card, live monitoring and terminal-event waiting handle
that state. The model turn wait has no bridge deadline in this mode.
`/stop`, `/new`, `/quit` and local shutdown continue to control the session.
The 60-second approval decision timeout and bounded Telegram I/O retries still
apply. Unrecoverable failures close the session and perform the existing
cleanup. Availability depends on a running local computer and bridge process.
