# agy2pi - Antigravity CLI sessions -> Pi sessions

Convert the conversation history stored by the Antigravity CLI (`agy`) into Pi coding-agent sessions, so a session started in Antigravity can be continued natively in Pi - including on a different provider or model (DeepSeek, Claude, ...) - without going through ACP again.

Python 3.11+, standard library only. The tool is read-only on the Antigravity store: it snapshots the SQLite databases through the backup API into a temp directory, never writes into `~/.gemini`, and never reads credentials (`oauth_creds.json`, `google_accounts.json`, `settings.json`).

Status: implemented and validated against the two real conversations on this machine, which are already migrated into `~/.pi/agent/sessions` and visible in Pi's `/resume`. A live continuation prompt was deliberately not sent (it would spend real quota). Validation stops at Pi's own loader plus an append-and-reload test.

## Quick start

```pwsh
$Env:PYTHONPATH = 'C:\pi-from-agy\src'

python -m agy2pi.cli list                                    # what the store contains
python -m agy2pi.cli convert --all                           # write into ~/.pi/agent/sessions
python -m agy2pi.cli convert <conversation-id> --dry-run     # what would be written
python -m agy2pi.cli validate --all --acp-check              # convert to a scratch dir and run every check
python -m agy2pi.cli verify <session.jsonl> --write-test     # Pi loads it and can append to it
python -m agy2pi.cli audit <conversation-id>                 # source vs the installed session
python -m agy2pi.cli acp-check <conversation-id>             # DB-derived counts vs an `agy acp` replay
```

`pip install -e .` provides the same commands as `agy2pi`. `--json` and `--manifest <path>` produce machine-readable output. `--store <dir>` points at a different Antigravity store. `convert` also takes `--out <dir>` (target sessions directory), `--dry-run`, `--overwrite`, `--subagents on|off`, `--tool-rename pi|none`, `--images reference|inline|skip`, `--max-image-bytes N`, `--acp-check`, `--write-test` and `--pi-module <dist/core>`. `validate` adds `--child-limit N` for loader-testing child sessions.

## What is converted

| Antigravity | Pi |
|---|---|
| user turn (`step_type 14`) | `message` role `user` - text plus `image` blocks or `agy.image` references |
| planner turn (`step_type 15`) | one `message` role `assistant` per model call |
| thinking text (`f20.f3`) | content block `{type: "thinking"}` |
| tool call (`f20.f7`) | content block `{type: "toolCall"}` with `thoughtSignature` = base64 of the raw signature bytes |
| tool result (`step_type 132`) | `message` role `toolResult`, paired by call id, with images |
| system notice (`step_type 101`, e.g. "Task ... finished") | `custom_message` with `customType: "antigravity.system"`, `display: false` (stays in context) |
| quota / limit notice (`step_type 17`) | `custom` entry `agy.notice` (not in context) |
| checkpoint / compaction (`step_type 23`) | `compaction` entry - summary, `tokensBefore`, `usage`, `firstKeptEntryId`, `fromHook: true` |
| step media (`brain/.../logs/media/*`) | `custom` entry `agy.image` with absolute path, size and mime type (or inline base64 blocks) |
| subagent task log (`tasks/task-N.log`) | separate child session with `header.parentSession` |
| per-turn token usage | `message.usage` with `cost` zeros (Antigravity is subscription-billed) |
| runtime model (`gemini-4-neon-high`) | `model` = public id `gemini-4-neon`, `responseModel` = runtime id, `thinkingLevel` = `high` |
| conversation UUID | Pi session `id` and file name. Conversation title -> `session_info.name` |
| `parent_references` lineage | recorded in the `agy.migration` provenance entry |

Tool calls are renamed to Pi vocabulary by default - `run_command`->`powershell`, `read_file`->`read`, `write_file`->`write`, `edit_file`->`edit` - with arguments mapped (`{Path, StartLine, EndLine}` -> `{path, offset, limit}`, `{Path, Target, Replacement}` -> `{path, edits:[{oldText,newText}]}`, `{CommandLine}` -> `{command}`). Unmapped fields are kept under `_agy`, unknown tools keep their exact names and arguments, and `--tool-rename none` preserves everything verbatim. `update_steps` and `manage_task` have no Pi builtin and are kept as recorded, because dropping a call would corrupt the transcript.

## Thinking and encrypted signatures

Antigravity attaches an opaque, encrypted thought signature to tool calls - 1,821 bytes on the sampled step, confirmed independently by `sourceMetadata.tool.toolCall.thinkingSignature` in `brain/.../messages/*.json`. The bytes are copied verbatim and base64-encoded into `toolCall.thoughtSignature`, which is the exact field Pi validates and replays for the same provider/API/model. Nothing here decrypts anything, and no signature is ever attached to a different model's turn.

Thinking text itself carries no signature in these sessions: it is stored as a plain `{type: "thinking", thinking}` block. On continuation Pi applies its own cross-model policy - same provider/API/model keeps thinking and signatures, a different model turns non-empty thinking into plain text, drops redacted blocks and strips foreign signatures. That behaviour is the reason migration can stay dumb about model switching.

Model ids matter for that replay: Pi compares `message.model` with the selected model's id, so assistant messages record the public id (`gemini-4-neon`) while the runtime tier (`gemini-4-neon-high`) lives in `responseModel` and the level in `thinkingLevel`.

## Compaction and checkpoints

Antigravity records its compactions in two places, both verified on the conversation that compacted 13 times:

| Source | Where | Shape | Availability |
|---|---|---|---|
| DB | `step_type 23`, payload `f30.f5` | raw summary text `<summary>...</summary>`, 16,464 chars in the sample. `f30.f1` = 12 (subtype), `f30.f12` = own step index, `f30.f14` = carried media refs | only the newest checkpoint kept its payload (1 of 13) |
| Transcript | `transcript_full.jsonl`, `type: "CHECKPOINT"` | the whole "# Resuming from a compaction ..." turn embedding `<summary>...</summary>` (13.2k-22.4k chars), plus the summarisation request's `input` / `cache_read` / `output` tokens | all 13 |

Each checkpoint becomes a Pi `compaction` entry:
- `summary` - inner text of the outermost `<summary>...</summary>`. Pi wraps summaries in `<summary>` itself, so Antigravity's wrapper is stripped once to avoid `<summary><summary>`. The untouched wrapper is preserved verbatim in an `agy.checkpoint` provenance entry.
- `tokensBefore` - recorded `input + cache_read` of the summarisation request, i.e. the context being replaced (515,527 in the sample). `details.agy.tokensBeforeSource` says `recorded` or `estimated`. An estimate is only used when the record is missing, never silently.
- `usage` - that request's tokens with zero cost, so session totals stay honest.
- `details` - `agy.checkpointStep`, which source produced the summary, and how the anchor was chosen.
- `fromHook: true` - the summary is not Pi-generated, so Pi will not auto-carry its file lists. `systemMessage` is omitted. The next request writes a fresh prompt checkpoint.

`firstKeptEntryId` is the interesting part: Antigravity compacts mid-turn (sample: user turn 5493 -> checkpoint 5494 -> answer 5495), so keeping from the next entry would summarise away the user's live request. The anchor is therefore the entry that starts the turn in progress at the checkpoint, falling back to the next entry and then to retain-none. Pi supports cutting mid-turn (its "split user-message span" path) and every one of the 13 anchors resolves.

Pi keeps only the latest compaction on the path as the checkpoint but stores the earlier ones for `/tree`, and each compaction's summarised span starts at the previous kept boundary - so importing all 13 reproduces Antigravity's progressive summaries instead of collapsing them. Because the summary is plain text it also survives a provider switch, which thinking signatures do not.

Not migrated from the resume wrapper (kept in provenance instead): the "# User Requests" list, the `<ADDITIONAL_METADATA>` block, and the "# Conversation Logs" pointers to `transcript.jsonl` / `transcript_full.jsonl`.

## Subagents

Antigravity's background tasks surface as `manage_task` tool calls (`status` / `kill`), `101` system messages announcing `Task id "<conv>/task-N" finished with result: ...`, and `tasks/task-N.log` files. The task number matches the step index that launched it, which is how the brief is recovered without inventing anything.

Each task becomes a child Pi session named `subagent task-N`, with `header.parentSession` pointing at the converted parent, `custom` entry `agy.subagent` recording the task id, log path, brief source and completion result, the spawning brief as the user message (from the tool call at step N, else the assistant text, else the completion notice), and the task log as the assistant message. The parent chat stays linear: the subagent's work appears there as the tool call and its result, exactly as Pi's own `subagent/` extension would leave it.

274 child sessions were written on this machine (269 + 5). All loader-checked samples load, and every `parentSession` path exists.

## Media policy

`--images reference` (default) records an invisible `agy.image` entry per step with each file's absolute path, size and mime type. Pi's own `read` tool can open those files, sessions stay small, and the bytes stay in the Antigravity store. `--images inline [--max-image-bytes N]` embeds base64 blocks so the model sees the images as part of the conversation. `--images skip` counts only. Files skipped for any reason (missing, unreadable, over the cap) are listed next to the session as `<session>.skipped-images.json`.

Inlining everything is what produced a 364 MB session for the large conversation (771 media files, 313 MB on disk), so reference mode is the default: the same session is 13.6 MB.

## Target format (Pi v3 session JSONL)

Written to `~/.pi/agent/sessions/--<mangled-cwd>--/<timestamp>_<session-id>.jsonl`, with the Antigravity conversation UUID reused as the session id so a migration is idempotent. Entry ids are deterministic counters, so repeated conversions are byte-stable. Entries form a single chain (`id` / `parentId`), which keeps `/tree`, `/fork` and `/clone` working later.

The constructs relied on, from `docs/session-format.md`, `docs/message-types.md` and Pi's own source:
- `session` header: `version: 3`, `id`, ISO `timestamp`, `cwd`, optional `parentSession`.
- `session_info` carries the display name shown by `/resume` instead of the first message.
- `message` entries store an `AgentMessage`. Message timestamps are Unix ms while entry timestamps are ISO 8601.
- `ThinkingContent.thinkingSignature` and `ToolCall.thoughtSignature` are opaque, provider-specific replay state - the only portable carrier for encrypted reasoning.
- `compaction` replaces entries before `firstKeptEntryId` with a `<summary>` block and is both a cut point and a turn start.
- `custom_message` participates in context (`display: false` hides it in the TUI). `custom` never does.
- No leading system message is required: Pi persists the prompt and tool loadout with the first request of a resumed session.

## Source format (modern Antigravity CLI)

```
~/.gemini/antigravity-cli/
|- conversations/<conversation-uuid>.db       authoritative step history (SQLite, protobuf steps)
|- conversation_summaries.db                  picker index: title, preview, timestamps, workspace uris
|- history.jsonl                              recent prompt strings
*- brain/<conversation-uuid>/.system_generated/
   |- logs/transcript.jsonl                   readable mirror (no thinking)
   |- logs/transcript_full.jsonl              readable mirror incl. thinking, model, tokens, media
   |- logs/media/step_<n>_media_<k>.<ext>     images produced or consumed at step n
   |- messages/<uuid>.json                    harness <-> agent outbox. Tool metadata incl. thinkingSignature
   |- steps/<n>/output.txt                    full (untruncated) tool output
   *- tasks/task-<n>.log                      subagent task result text
```

The `conversations` table layout that matters: `steps(idx, step_type, status, metadata, error_details, step_payload, step_format)`, `trajectory_meta(trajectory_id, cascade_id, trajectory_type, source)`, `trajectory_metadata_blob(id, data)`, `parent_references(idx, data)`, and auxiliary `gen_metadata` / `executor_metadata` / `battle_mode_infos`.

Step types and statuses observed in real data: `14` user input, `15` planner response, `17` quota/limit notice, `23` checkpoint, `101` system message, `132` generic tool result. Status `3` done, `5` done (bulk historical rows), `6` non-error terminal (interrupted tool), `7` error.

Verified protobuf field map:

| Message | Fields used |
|---|---|
| `Step` (root) | `f1` type, `f4` status, `f5` metadata, `f19` user payload, `f20` planner payload, `f30` checkpoint payload, `f24` notice text, `f140` generic-tool payload |
| user payload (`f19`) | `f2` visible user text, `f3` the same text wrapped in `<USER_REQUEST>` plus metadata blocks |
| planner payload (`f20`) | `f1` visible assistant text, `f3` visible thinking text, `f6`/`f15` message id, `f7` repeated tool call, `f11` counters |
| tool call (`f20.f7`) | `f1` id (`call_...`), `f2` name, `f3` JSON arguments, `f7` opaque signature bytes |
| generic tool (`f140`) | repeated `f1` argument-map entries (key/value), `f2` result text |
| checkpoint (`f30`) | `f1` subtype 12, `f5` summary text, `f11` counters, `f12` own step index, `f14` carried media refs |
| metadata (`f5`) | `f4` the call a tool result answers (id + name), `f12` conversation id, `f20` trajectory/step/conversation identity |

Transcript mirror records (`transcript_full.jsonl`) carry `step_index`, `type` (`USER_INPUT` / `PLANNER_RESPONSE` / `GENERIC` / `SYSTEM_MESSAGE` / `CHECKPOINT`), `status`, `created_at`, `model`, `input_tokens`, `cache_read_tokens`, `output_tokens`, `thinking`, `tool_calls`, `content`, `media`.

## Prior art and how this differs

| Project | What it is | Reused | Diverged |
|---|---|---|---|
| `xhluca/session-migrate` | 18-harness session migrator with a clean-room Antigravity adapter pinned to `agy` 1.1.16 / 1.4.12 on Linux x86-64 | The SQLite/protobuf layout, `Step` field baseline, summary-index layout, the "validated with the real client" posture, and its `docs/pi-thinking-traces.md` description of Pi's thinking persistence | It refuses to copy thinking text or signatures (counted as `thinking:private`), is pinned to two Linux binaries, and targets "portable dialogue". This tool targets a resumable working session on the local Windows store and preserves signatures verbatim |
| `xhluca/antigravity-session-interoperability` | Field-map notes plus a synthetic fixture generator | `docs/format.md` as the starting wire map | Extended with what thinking (planner `f3`) and signatures (call `f7`) need |
| `pi-agy-provider`, `ahati/pi-agy-mode`, `firespoon/pi-antigravity-bridge` | Transport shims that run `agy` models inside Pi | - | They do not migrate history |

## What ACP can and cannot do for a migration

`agy acp --stdio` advertises `loadSession` and `sessionCapabilities: resume, close, load, list, additionalDirectories, fork`. Empirically:
- `session/list` returns `sessionId` (the conversation UUID), `cwd`, `title` and `updatedAt` - useful metadata.
- `session/load {sessionId: <conversation uuid>}` streams the history as `session/update` notifications: `user_message_chunk`, `agent_thought_chunk`, `agent_message_chunk`, `tool_call` (with `toolCallId`, `name`, `args`, `title`, `kind`, `status`, `rawInput`, `rawOutput`), plus `usage_update`, `session_info_update`, `available_commands_update`. The notifications arrive after the `session/load` response, so a client that counts immediately sees zero.
- `session/resume` replays no messages.
- For a conversation without compaction the replay matched the database exactly (4 users / 41 thoughts / 2 texts / 76 tool calls). For a conversation with 13 checkpoints it replayed a bounded, model-facing subset (194 / 69 / 372 / 242) - so ACP is authoritative as a cross-check only when no checkpoint exists, and advisory otherwise.

ACP therefore cannot replace the store reader: it carries no thought signatures, no step boundaries and no per-turn usage. It is used here for metadata, as a drift detector, and (`acp-check`) as an independent structural echo of the database.

## Architecture

```
C:\pi-from-agy\
|- README.md                     this file
|- manifests/                    conversion manifests written by `convert --all`
|- pyproject.toml                no runtime dependencies. `agy2pi` entry point
|- src/agy2pi/
|  |- protobuf.py                bounded protobuf wire reader (+ encoder for fixtures)
|  |- store.py                   store layout, SQLite snapshots, summary index, task/step files
|  |- reader.py                  step rows + transcript mirror -> portable steps, call/result pairing
|  |- conversation.py            snapshot + transcript + summaries -> Conversation
|  |- model.py                   portable step/call/usage dataclasses, drop counters
|  |- map_tools.py               tool name/argument mapping, runtime model -> public id + level
|  |- images.py                  image policy resolution (reference / inline / skip)
|  |- pi_writer.py               Pi v3 JSONL writer, deterministic ids, compaction anchors
|  |- subagents.py               task logs -> child sessions with parentSession
|  |- verify.py                  source-vs-session audit + Pi loader bridge
|  |- validate.py                verbatim content equality checks
|  |- acp.py                     optional `agy acp` replay cross-check
|  |- pi_verify.mjs              loads a session with Pi's own SessionManager
|  *- cli.py                     list / convert / verify / audit / acp-check / validate
*- tests/                        synthetic fixture store + 12 pytest cases
```

## Fidelity and safety rules

- Never fabricate: unknown or undecodable data becomes a `custom` provenance entry or a counter, never text.
- Preserve opaque state verbatim: signature bytes are copied as-is and base64-encoded only at the Pi boundary. Thinking text is copied even though nothing here can decrypt or interpret it.
- Read-only on Antigravity: every database is read from a backup-API snapshot in a temp directory. The live store is never written, moved or locked.
- Idempotent, collision-safe publishing: the target file is written to a temp name and moved into place, an existing session is never overwritten without `--overwrite`, and the session id is the conversation UUID.
- Complete tool pairing: every result is paired with a call. Calls that the store pruned are rebuilt from the result metadata plus the transcript rather than invented, and an orphan result only ever gets a clearly marked synthetic call.
- `cwd` must exist: the workspace path is taken from the summary index, checked on disk, and only then written into the header (`cwdOriginal` records the original when a fallback was needed).
- A manifest per conversion counts conversions, drops, skipped media and subagent sessions, so nothing silently disappears.

## Validation

Every `convert`/`validate` runs four independent checks:
- Structural audit - counts and totals against the source: user/assistant messages, tool calls and results, thinking blocks and their total characters, signature count and total bytes, compaction count and summary characters, images.
- Verbatim content lookup - each source string looked up in the produced file: user texts, assistant texts, thinking traces, tool-call name+argument pairs, tool results and system notices, compaction summaries, and signature blobs compared as bytes.
- Pi round-trip - Pi's own `SessionManager` opens the file, `buildSessionContext()` is non-empty with sane `contextRoles`, no tool result is unpaired, compaction anchors resolve and summaries are not double-wrapped. With `--write-test` Pi also appends a message to a copy and re-opens it.
- `agy acp` cross-check (optional, local, no model calls) - the replay counts must match the database-derived events, or be reported as observations for compacted conversations.

For the large conversation the content lookup verified 194 user texts, 369 assistant texts, 925 thinking traces, 3,295 call name+argument pairs, 3,568 tool results/system notices, 13 summaries and 111 signature blobs with zero misses. The write test grew the file from 6,508 to 6,509 entries and the context from 276 to 277. `/resume` discovery lists all 8 converted conversations with their titles plus 274 subagent sessions, 15.6 MB across 282 files.

## Known limits and open questions

- Pruned planner payloads. Antigravity prunes older planner payloads but keeps tool results, so 3,059 of 3,295 calls in the large conversation had no payload. They are rebuilt from result metadata plus the transcript's `tool_calls` entry. `read_links.recovered_calls` / `recovered_arguments` report exactly how many, and arguments survive for all of them.
- Signature availability. A signature exists only where the planner payload survived (111 of 3,295 calls here). Calls without one stay unsigned, which Pi handles as an ordinary unsigned call.
- Empty and interrupted turns. 32 planner steps carried no text, thinking or calls, and 13 tool results were empty. They are dropped or replaced with a placeholder and counted, never invented. Status `6`/`7` steps map to `isError` / `stopReason: "error"`.
- User-less branches. Six stored conversations are branches with no user turn of their own (they start mid-conversation). They convert into sessions whose context begins with an assistant message. That is faithful to the source, and Pi accepts it, but such a session reads oddly in the selector.
- Store version drift. `agy` 1.5.29 is newer than any version the prior-art adapters verified, and the store carries no producer-version marker. Unknown step types fail closed into provenance entries, and `acp-check` catches structural drift early.
- Tool renaming is a judgement call - cosmetic for the four mapped tools, lossless elsewhere. `--tool-rename none` keeps the original vocabulary.
- Not migrated: permissions, battle-mode state, executor metadata, UI render info, skill/flow registrations, and the untruncated `steps/<n>/output.txt` files (the recorded result text already points at them).
- Legacy transports are out of scope: only the modern `~/.gemini/antigravity-cli` store is read. Sessions from the older `pi-antigravity` OAuth client are not covered, and writing back into Antigravity is `session-migrate`'s job.
- Open: a live continuation test (same model to confirm signature replay, then another provider to confirm thinking degrades to text) still needs to be run manually with real quota.

## How the format was established

All of it came from read-only probing of the local store and the local CLI, then cross-checked against real data: dump the SQLite schema, decode `steps.step_payload` field by field, compare with `transcript_full.jsonl` per step index, read `conversation_summaries.db` for titles and workspaces, inspect `brain/.../messages/*.json` for the tool-call metadata, and replay conversations through `agy acp` (`initialize` -> `session/list` -> `session/load`, counting `session/update` notifications) as an independent view. The resulting field map is the table in "Source format" above. The reader in `src/agy2pi/reader.py` is the executable version of it, and `tests/fixture.py` builds a synthetic store from the same map so the format knowledge is testable without any real transcript.

Evidence worth keeping:
- Step 5 of `13b32b7b...`: `f20.f3` = 308-char thinking text, `f20.f7` = one `run_command` call whose `f7` subfield is a 1,821-byte opaque blob - the encrypted thought signature, mirrored by `sourceMetadata.tool.toolCall.thinkingSignature` in `messages/b4788356....json`.
- Checkpoints of `680f50a7...`: step type `23` at indexes 310, 838, 1270, 1679, 2073, 2588, 3021, 3522, 3857, 4278, 4730, 5087, 5494. Each is followed by a planner step and preceded by a tool result, system message or user turn. Only index 5494 kept its DB payload, all 13 kept a transcript `CHECKPOINT` record with a `<summary>` of 13.2k-22.4k chars (for example 2,931 input / 512,596 cache-read / 5,403 output tokens at index 5494).
- Compaction behaviour of Pi itself, verified in `dist/core/compaction` and by real `compaction` entries on this machine: `createCompactionSummaryMessage(summary, tokensBefore, timestamp)`, the `"The conversation history before this point was compacted into the following summary:\n\n<summary>\n"` wrapper, the requirement that `firstKeptEntryId` be a real entry, and the rule that repeated compaction starts at the previous kept boundary.

## Pi references used

- `pi-antigravity/docs/session-format.md` - v3 JSONL header, entry types (`message`, `model_change`, `thinking_level_change`, `session_info`, `custom`, `custom_message`, `compaction`, `label`), tree rules, `buildSessionContext()` semantics, file naming.
- `pi-antigravity/docs/message-types.md` - `TextContent.textSignature`, `ThinkingContent.thinkingSignature` / `redacted`, `ToolCall.thoughtSignature`, `Usage`.
- `pi-antigravity/docs/compaction.md` - compaction entry structure, cut-point rules, split user-message spans, summary format.
- `@earendil-works/pi-ai/dist/api/transform-messages.js` and `google-shared.js` - the cross-model policy imported thinking flows through (same model keeps signatures. Different model converts thinking to text, drops redacted blocks, strips signatures) and the base64 validation Pi applies to Gemini thought signatures.
- `examples/extensions/subagent/` - Pi's idiomatic subagent: a tool that spawns its own session, which is what the child sessions mirror.
