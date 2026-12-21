# Codex Telegram Bridge

Status: concept / design proposal. Nothing is implemented yet.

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
- Only deliberate requests from that operator are eligible as agent prompts.
  Forwarded, quoted, historical, and unrelated chat messages are not commands.
- Use only preselected local workspaces and retain default sandbox restrictions.
  No direct remote shell interface or unattended privilege escalation.
- Require explicit local approval for security-sensitive actions. A chat message
  cannot disable safeguards or override approval requirements.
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
