# agy2pi - Antigravity CLI sessions -> Pi sessions

Convert the conversation history stored by the Antigravity CLI (`agy`) into Pi coding-agent sessions, so a session started in Antigravity can be continued natively in Pi - including on a different provider or model (DeepSeek, Claude, ...) - without going through ACP again.

Python 3.11+, standard library only. The tool is read-only on the Antigravity store: it snapshots the SQLite databases through the backup API into a temp directory, never writes into `~/.gemini`, and never reads credentials (`oauth_creds.json`, `google_accounts.json`, `settings.json`).

Status: implemented and validated on Linux against all 24 conversations in this machine's Antigravity store (21 with steps, 3 empty). They are migrated into `~/.pi/agent/sessions` as 21 parent sessions plus 250 task child sessions, and all 271 load through Pi 1.10.0's own `SessionManager`. This is a Linux port of a tool first validated on Windows. The Linux run also fixed nested user/tool-result protobuf decoding and recovered signatures from the harness message outbox.

Imports are append-only merges: re-running `convert` adds only the steps Antigravity gained and never rewrites a session, so work continued in Pi survives (see "Re-running a conversion"). No live continuation prompt was sent (it would spend real quota): validation stops at Pi's loader, `buildSessionContext()`, a discovery pass, an append-and-reload test, and merge tests that assert the original bytes are a prefix of the merged file.

## Quick start

```bash
export PYTHONPATH="$PWD/src"

python -m agy2pi.cli list                                    # what the store contains
python -m agy2pi.cli convert --all                           # write into ~/.pi/agent/sessions
python -m agy2pi.cli convert <conversation-id> --dry-run     # what would be written
python -m agy2pi.cli validate --all                          # convert to a scratch dir and run every check
python -m agy2pi.cli verify <session.jsonl> --write-test     # Pi loads it and can append to it
python -m agy2pi.cli audit <conversation-id>                 # source vs the installed session
python -m agy2pi.cli acp-check <conversation-id>             # DB-derived counts vs an `agy acp` replay
```

On Windows PowerShell the only difference is `$Env:PYTHONPATH = 'C:\pi-from-agy\src'`. `list` defaults to `~/.gemini/antigravity-cli` and also accepts `--store` or `AGY_STORE`.

`pip install -e .` provides the same commands as `agy2pi`. `--json` and `--manifest <path>` produce machine-readable output. `convert` also takes `--out <dir>` (target sessions directory), `--dry-run`, `--subagents on|off`, `--tool-rename pi|none`, `--shell-tool auto|bash|powershell`, `--images reference|inline|skip`, `--max-image-bytes N`, `--acp-check`, `--write-test` and `--pi-module <dist/core>`. `validate` adds `--child-limit N` for loader-testing child sessions. `--acp-check` launches the real `agy acp`. On a slow network it is optional and is not needed for the structural/content/Pi checks. There is no `--overwrite` or `--force`: `convert` always merges (see "Re-running a conversion").

## What is converted

| Antigravity | Pi |
|---|---|
| user turn (`step_type 14`) | `message` role `user` - text plus `image` blocks or `agy.image` references |
| planner turn (`step_type 15`) | one `message` role `assistant` per model call |
| thinking text (`f20.f3`) | content block `{type: "thinking"}` |
| tool call (`f20.f7`) | content block `{type: "toolCall"}` with `thoughtSignature` = base64 of the raw signature bytes |
| tool result (`step_type 132`) | `message` role `toolResult`, paired by call id, with images and `details.agy.outputPath` when the full output was saved |
| edit result (`f140.f2.f6`, typed `FileEdit`) | `toolResult.details.diff` / `patch` / `firstChangedLine` in Pi's native display format. 604 results decode agy's exact line list, 370 use the recorded call arguments as a fallback |
| transcript retry/failure records | `custom` entry `agy.transcriptError` (provenance. All 111 preserved, never invented into context) |
| system notice (`step_type 101`, e.g. "Task ... finished") | `custom_message` with `customType: "antigravity.system"`, `display: false` (stays in context) |
| quota / limit notice (`step_type 17`) | `custom` entry `agy.notice` with decoded text, detail and HTTP/error code (not in context) |
| checkpoint / compaction (`step_type 23`) | `compaction` entry - summary, `tokensBefore`, `usage`, `firstKeptEntryId`, `fromHook: true`, artifacts in `details.agy.artifacts` |
| checkpoint artifacts (`f30.f14`) | path/name/description/size in the compaction's `details.agy.artifacts` (6 refs to 2 files here) |
| full tool output (`steps/<n>/output.txt`) | `toolResult.details.agy.outputPath` + `outputBytes` (3,882 files, 57 MB, not inlined) |
| step media (`brain/.../logs/media/*`) | `custom` entry `agy.image` with absolute path, size and mime type (or inline base64 blocks) |
| subagent task log (`tasks/task-N.log`) | separate child session with `header.parentSession`. Full log preserved |
| per-turn token usage | `message.usage` with `cost` zeros (Antigravity is subscription-billed) |
| runtime model (`gemini-4-neon-high`) | `model` = public id `gemini-4-neon`, `responseModel` = runtime id, `thinkingLevel` = `high` |
| conversation UUID | Pi session `id` and file name. Conversation title -> `session_info.name` |
| nested/research conversation (`parent_conversation_id`) | `header.parentSession` to the converted parent, plus full lineage in `agy.migration` |
| `parent_references`, `trajectory_meta`, `trajectory_metadata_blob` | decoded lineage/workspace/git provenance in `agy.migration.data.lineage` (`rawBase64` keeps the original blob) |

Tool calls are renamed to Pi vocabulary by default - `run_command`->`bash` on POSIX / `powershell` on Windows (`--shell-tool` overrides), `read_file`->`read`, `write_file`->`write`, `edit_file`->`edit` - with arguments mapped (`{Path, StartLine, EndLine}` -> `{path, offset, limit}`, `{Path, Target, Replacement}` and multi-edit `{Path, Edits:[...]}` -> `{path, edits:[{oldText,newText}]}`, `{CommandLine, TimeoutMs}` -> `{command, timeout:<seconds>}`). Unmapped fields are kept under `_agy`, unknown tools keep their exact names and arguments, and `--tool-rename none` preserves everything verbatim. `update_steps` and `manage_task` have no Pi builtin and are kept as recorded, because dropping a call would corrupt the transcript.

Edit calls are the one place where a naive migration looks correct in the JSONL but looks empty in Pi's TUI. Pi's `edit` renderer shows `ToolResultMessage.details.diff`. A live Pi run gets it from `generateEditDiff`, while a migrated session has no file snapshot at that point. agy stores the content in two places: the recorded tool-call arguments always carry `Target`/`Replacement` or `Edits`, and 604 of 975 successful edit results carry a typed `FileEdit` in `f140.f2.f6` with the complete old/new line list (type 3 = context, 2 = removed, 1 = added). The writer decodes that line list first, falls back to the call arguments for the remaining edits, and writes the diff into the tool result. The same content is therefore visible in Pi with real line numbers and context, without inventing anything.

## Thinking and encrypted signatures

Antigravity attaches an opaque, encrypted thought signature to tool calls - 1,821 bytes on one sampled Windows step and 1.5-6.6 KB in the larger Linux conversations. The bytes are copied verbatim and base64-encoded into `toolCall.thoughtSignature`, which is the exact field Pi validates and replays for the same provider/API/model. Nothing here decrypts anything, and no signature is ever attached to a different model's turn.

The `brain/.../messages/*.json` outbox records the launching call again under `sourceMetadata.tool.toolCall`. That is used as an independent check and to recover signatures whose planner payload was pruned: 50 signatures were restored in the largest Linux conversation, and all 173 message signatures that still had a call matched byte-for-byte. On that store the migration preserves 2,336 signatures / 6,619,374 bytes.

Thinking text itself carries no signature in these sessions: it is stored as a plain `{type: "thinking", thinking}` block. On continuation Pi applies its own cross-model policy - same provider/API/model keeps thinking and signatures, a different model turns non-empty thinking into plain text, drops redacted blocks and strips foreign signatures. That behaviour is the reason migration can stay dumb about model switching.

Model ids matter for that replay: Pi compares `message.model` with the selected model's id, so assistant messages record the public id (`gemini-4-neon`) while the runtime tier (`gemini-4-neon-high`) lives in `responseModel` and the level in `thinkingLevel`.

## Compaction and checkpoints

Antigravity records its compactions in two places, both verified on the Windows conversation that compacted 13 times. The Linux store has 30 checkpoints across 6 conversations:

| Source | Where | Shape | Availability |
|---|---|---|---|
| DB | `step_type 23`, payload `f30.f5` | raw summary text `<summary>...</summary>`, 16,464 chars in the sample. `f30.f1` = 12 (subtype), `f30.f12` = own step index, `f30.f14` = carried media refs | only the newest checkpoint kept its payload (1 of 13) |
| Transcript | `transcript_full.jsonl`, `type: "CHECKPOINT"` | the whole "# Resuming from a compaction ..." turn embedding `<summary>...</summary>` (13.2k-22.4k chars), plus the summarisation request's `input` / `cache_read` / `output` tokens | all 13 |

Each checkpoint becomes a Pi `compaction` entry:
- `summary` - inner text of the outermost `<summary>...</summary>`. Pi wraps summaries in `<summary>` itself, so Antigravity's wrapper is stripped once to avoid `<summary><summary>`. The untouched wrapper is preserved verbatim in an `agy.checkpoint` provenance entry.
- `tokensBefore` - recorded `input + cache_read` of the summarisation request, i.e. the context being replaced (515,527 in the sample). `details.agy.tokensBeforeSource` says `recorded` or `estimated`. An estimate is only used when the record is missing, never silently.
- `usage` - that request's tokens with zero cost, so session totals stay honest.
- `details` - `agy.checkpointStep`, which source produced the summary, how the anchor was chosen, and any checkpoint artifacts (references to files such as the two plan markdowns in `brain/<conversation>/`).
- `fromHook: true` - the summary is not Pi-generated, so Pi will not auto-carry its file lists. `systemMessage` is omitted. The next request writes a fresh prompt checkpoint.

`firstKeptEntryId` is the interesting part: Antigravity compacts mid-turn (sample: user turn 5493 -> checkpoint 5494 -> answer 5495), so keeping from the next entry would summarise away the user's live request. The anchor is therefore the entry that starts the turn in progress at the checkpoint, falling back to the next entry and then to retain-none. Pi supports cutting mid-turn (its "split user-message span" path) and every one of the 13 anchors resolves.

Pi keeps only the latest compaction on the path as the checkpoint but stores the earlier ones for `/tree`, and each compaction's summarised span starts at the previous kept boundary - so importing all 13 reproduces Antigravity's progressive summaries instead of collapsing them. Because the summary is plain text it also survives a provider switch, which thinking signatures do not.

Not injected into context from the resume wrapper (kept verbatim in the `agy.checkpoint` provenance entry instead): the "# User Requests" list, the `<ADDITIONAL_METADATA>` block, and the "# Conversation Logs" pointers to `transcript.jsonl` / `transcript_full.jsonl`.

## Subagents

Antigravity's background tasks surface as `manage_task` tool calls (`status` / `kill`), `101` system messages announcing `Task id "<conv>/task-N" finished with result: ...`, and `tasks/task-N.log` files. The task number matches the step index that launched it, which is how the brief is recovered without inventing anything.

Each task becomes a child Pi session named `subagent task-N`, with `header.parentSession` pointing at the converted parent, `custom` entry `agy.subagent` recording the task id, log path, brief source and completion result, the spawning brief as the user message (from the tool call at step N, else the assistant text, else the completion notice), and the task log as the assistant message. The parent chat stays linear: the subagent's work appears there as the tool call and its result, exactly as Pi's own `subagent/` extension would leave it.

274 child sessions were written on the Windows machine. The Linux store has 250 task logs across 6 conversations (17 + 5 + 15 + 61 + 48 + 104). All 250 became child sessions, every child has a brief and completion result, and every task log is preserved whole (the largest is 23 MB. The guard only trips above 50 MB and reports `truncated`).

## Media policy

`--images reference` (default) records an invisible `agy.image` entry per step with each file's absolute path, size and mime type. Pi's own `read` tool can open those files, sessions stay small, and the bytes stay in the Antigravity store. `--images inline [--max-image-bytes N]` embeds base64 blocks so the model sees the images as part of the conversation. `--images skip` counts only. Files skipped for any reason (missing, unreadable, over the cap) are listed next to the session as `<session>.skipped-images.json`.

Inlining everything is what produced a 364 MB session for the large Windows conversation (771 media files, 313 MB on disk), so reference mode is the default. The Linux store only carries 4 media files. All 4 are referenced, sizes verified, and none was skipped.

## Full tool outputs

When Antigravity truncates a tool result it saves the full text under `brain/<conversation>/.system_generated/steps/<n>/output.txt` and the transcript's visible result points at that file. The migration records the path and size in `toolResult.details.agy` for every such file (3,882 files / 56,989,106 bytes here) instead of inlining 57 MB into the conversation. The files stay in the Antigravity store, just like reference-mode images. `audit` verifies that every referenced file still exists and has the recorded size.

## Re-running a conversion

Both stores are append-only, so a conversion is a merge, not a replace: the file is never rewritten, only appended to, and entries Pi added while the user continued the session are kept. The target path is content-addressed - `<start timestamp>_<conversation uuid>.jsonl` under `--<mangled cwd>--`, where the timestamp is the source conversation's first record (never the moment of conversion) and the id is the Antigravity conversation UUID - so converting the same conversation twice always targets the same file and never creates a second session. `convert --all` reports `created`, `appended`, `branched` or `unchanged` for every conversation.

What a merge does, in order:
- It builds the full session from the current Antigravity steps (deterministic entry ids, so the result for a given source is byte-stable).
- It reads the import bookmark next to the session, `<session>.agy2pi.json`, which records how many source steps were imported, the byte range and sha256 of every segment this tool wrote, and the id of the imported tip.
- It verifies those segments are still intact, then appends only the entries belonging to steps that were not imported yet. Nothing that is already in the file is rewritten.

Four cases follow from that:

| Situation | Result |
|---|---|
| no session yet | `created`: the whole session is written |
| Antigravity gained steps, Pi did not continue | `appended`: the new entries continue the imported chain, so the new turn is the current leaf |
| Pi continued, Antigravity has nothing new | `unchanged`: nothing is written. Pi's entries are untouched |
| both grew | `branched`: the new Antigravity steps are appended as a sibling branch hanging off the previously imported tip, Pi's own continuation stays a separate branch, and a final `custom` entry `agy.merge` (not in context) records the branch and keeps Pi's line as the current leaf. `/tree` shows both. Continuing in Pi does not silently jump back to the Antigravity line. |

So a second `convert --all` is a no-op: it exits 0 and leaves every session and every child session alone. A later import continues whichever branch it belongs to, because the bookmark tracks the imported tip. It never re-attaches new Antigravity turns under Pi's continuation as if they had happened after it.

Child task sessions are reconciled on every run: a deleted child is recreated, and a child that was continued in Pi is left untouched and reported per task. Their hashes live in the parent's bookmark, so the converter can tell its own stale output (safe to regenerate) from a session the user has moved forward.

Two edge cases are handled explicitly rather than with a flag. A session written by an older build (before bookmarks existed) is adopted when its first entries match the current build byte for byte, which is how the eight sessions on this machine were recognised. A session whose imported entries were changed in place cannot be recognised as either an extension or a previous import, so `convert` reports the conflict and leaves the file alone. There is nothing to overwrite it with and no flag to force it.

One consequence worth knowing: because the timestamp is the source's first record, a session whose Antigravity conversation is deleted and recreated under the same UUID would keep the same path.

## Target format (Pi v3 session JSONL)

Written to `~/.pi/agent/sessions/--<mangled-cwd>--/<timestamp>_<session-id>.jsonl`, with the Antigravity conversation UUID reused as the session id so a migration is idempotent. Entry ids are deterministic counters, so repeated conversions are byte-stable. Entries form a tree (`id` / `parentId`). A fresh import is a single chain, and a merge that races Pi's continuation adds a sibling branch, which keeps `/tree`, `/fork` and `/clone` working.

The constructs relied on, from `docs/session-format.md`, `docs/message-types.md` and Pi's own source:
- `session` header: `version: 3`, `id`, ISO `timestamp`, `cwd`, optional `parentSession`. Task child sessions always set it. The 15 non-empty nested/research conversations now set it to their `parent_conversation_id` session, and the same link is recorded in `agy.migration`.
- `session_info` carries the display name shown by `/resume` instead of the first message.
- `message` entries store an `AgentMessage`. Message timestamps are Unix ms while entry timestamps are ISO 8601.
- `ThinkingContent.thinkingSignature` and `ToolCall.thoughtSignature` are opaque, provider-specific replay state - the only portable carrier for encrypted reasoning.
- `compaction` replaces entries before `firstKeptEntryId` with a `<summary>` block and is both a cut point and a turn start.
- `custom_message` participates in context (`display: false` hides it in the TUI). `custom` never does. Migration provenance (`agy.migration`, `agy.notice`, `agy.transcriptError`, `agy.checkpoint`, `agy.image`) lives there.
- `ToolResultMessage.details` carries tool-specific data. Migration puts the full-output reference there, so it survives in the session without entering model context.
- No leading system message is required: Pi persists the prompt and tool loadout with the first request of a resumed session.

## Source format (modern Antigravity CLI)

```
~/.gemini/antigravity-cli/
|- conversations/<conversation-uuid>.db       authoritative step history (SQLite, protobuf steps)
|- conversation_summaries.db                  picker index: title, preview, timestamps, workspace, parent/nesting
|- annotations/<conversation-uuid>.pbtxt      picker title annotation (mirrors the summary title)
|- history.jsonl                              slash-command history with workspace/timestamp
|- implicit/*.pb                              Antigravity implicit-state blobs (not conversation history)
\- brain/<conversation-uuid>/.system_generated/
   |- logs/transcript.jsonl                   readable mirror (no thinking)
   |- logs/transcript_full.jsonl              readable mirror incl. thinking, model, tokens, media, retry errors
   |- logs/media/step_<n>_media_<k>.<ext>     images produced or consumed at step n
   |- messages/<uuid>.json                    harness <-> agent outbox. Tool metadata incl. thinkingSignature
   |- messages/read.json                      message read receipts (id -> true)
   |- steps/<n>/output.txt                    full (untruncated) tool output
   \- tasks/task-<n>.log                      subagent task result text
```

The `conversations` table layout that matters: `steps(idx, step_type, status, metadata, error_details, step_payload, step_format)`, `trajectory_meta(trajectory_id, cascade_id, trajectory_type, source)`, `trajectory_metadata_blob(id, data)`, `parent_references(idx, data)`, and auxiliary `gen_metadata` / `executor_metadata` / `battle_mode_infos`. `conversation_summaries` also carries `parent_conversation_id`, `nesting_depth`, `agent_name`, `project_id`, `app_data_dir`, `status`, `last_user_input_time`, `killed` and `preview`.

Step types and statuses observed in real data: `14` user input, `15` planner response, `17` quota/limit notice, `23` checkpoint, `101` system message, `132` generic tool result. Status `3` done, `5` done (bulk historical rows), `6` non-error terminal (interrupted tool), `7` error. Transcript records can repeat a step index (a retry or replay). The latest record matching the DB step type is used, and all retry errors are kept as provenance.

Verified protobuf field map:

| Message | Fields used |
|---|---|
| `Step` (root) | `f1` type, `f4` status, `f5` metadata, `f19` user payload, `f20` planner payload, `f30` checkpoint payload, `f24` notice text, `f140` generic-tool payload |
| user payload (`f19`) | `f2` plain visible user text when present. Otherwise `f3` is a one-field wrapper whose `f1` is the same text (the Linux store uses this shape for 34 prompts) |
| planner payload (`f20`) | `f1` visible assistant text, `f3` visible thinking text, `f6`/`f15` message id, `f7` repeated tool call, `f11` counters |
| tool call (`f20.f7`) | `f1` id (`call_...`), `f2` name, `f3` JSON arguments, `f7` opaque signature bytes |
| generic tool (`f140`) | repeated `f1` argument-map entries (duplicates of the call arguments, used for recovery), `f2` result envelope. Older stores put text at `f2.f1`, newer stores nest it (`f2.f3.f10.f3...`) |
| notice (`f24`) | `f3` envelope: `f1` short text, `f2` error text, `f3` full detail, `f7` code |
| checkpoint (`f30`) | `f1` subtype 12, `f5` summary text, `f11` counters, `f12` own step index, `f14` artifact refs (`f1` name, `f3` URI, `f6.f2` description) |
| generic result envelope (`f140.f2`) | `f1` rendered result text, `f3` status/tool metadata, `f6` typed `FileEdit`, `f7` full-output URI |
| `FileEdit` (`f140.f2.f6`) | `f1` type URL `type.googleapis.com/exa.cortex.core.tools.FileEdit`, `f2.f2` path, `f2.f3.f3` repeated line `{f1 text, f2 type}`, `f2.f4` added/removed counts |
| metadata (`f5`) | `f4` the call a tool result answers (id + name), `f12` conversation id, `f20` trajectory/step/conversation identity |

Transcript mirror records (`transcript_full.jsonl`) carry `step_index`, `source`, `type` (`USER_INPUT` / `PLANNER_RESPONSE` / `GENERIC` / `SYSTEM_MESSAGE` / `CHECKPOINT` / `ERROR_MESSAGE`), `status`, `created_at`, `model`, `input_tokens`, `cache_read_tokens`, `output_tokens`, `thinking`, `tool_calls`, `content`, `media`, and `error`. `source` is informational. `error` is preserved as `agy.transcriptError`. `transcript.jsonl` is the same log without thinking and is not needed.

Message outbox files add three things: the launching `toolCall` (id/name/arguments/thinkingSignature) for task completion messages, `stepPayload` copies of some user inputs, and `read.json` read receipts. The tool-call metadata is used to recover pruned signatures. The user copies and read receipts are duplicates/state and are not written to Pi.

## Prior art and how this differs

| Project | What it is | Reused | Diverged |
|---|---|---|---|
| `xhluca/session-migrate` | 18-harness session migrator with a clean-room Antigravity adapter pinned to `agy` 1.1.16 / 1.4.12 on Linux x86-64 | The SQLite/protobuf layout, `Step` field baseline, summary-index layout, the "validated with the real client" posture, and its `docs/pi-thinking-traces.md` description of Pi's thinking persistence | It refuses to copy thinking text or signatures (counted as `thinking:private`), is pinned to two Linux binaries, and targets "portable dialogue". This tool targets a resumable working session on the local Antigravity store (Linux and Windows) and preserves signatures verbatim |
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
pi-from-agy/
|- README.md                     this file
|- manifests/                    conversion manifests written by `convert --all`
|- pyproject.toml                no runtime dependencies. `agy2pi` entry point
|- src/agy2pi/
|  |- protobuf.py                bounded protobuf wire reader (+ encoder for fixtures)
|  |- store.py                   store layout, SQLite snapshots, summary index, URIs, task/step files
|  |- reader.py                  step rows + transcript/log/outbox -> portable steps, call/result pairing
|  |- conversation.py            snapshot + transcript + summaries + lineage -> Conversation
|  |- model.py                   portable step/call/usage dataclasses, drop counters
|  |- map_tools.py               tool name/argument mapping, runtime model -> public id + level
|  |- images.py                  image policy resolution (reference / inline / skip)
|  |- pi_writer.py               Pi v3 JSONL writer, deterministic ids, compaction anchors, append-only merge
|  |- subagents.py               task logs -> child sessions with parentSession
|  |- verify.py                  source-vs-session audit + cross-platform Pi loader discovery
|  |- validate.py                content, transcript-alignment and child-session checks
|  |- acp.py                     optional `agy acp` replay cross-check
|  |- pi_verify.mjs              loads a session with Pi's own SessionManager
|  \- cli.py                     list / convert / verify / audit / acp-check / validate
\- tests/                        synthetic fixture store + 34 pytest cases
```

## Fidelity and safety rules

- Never fabricate: unknown or undecodable data becomes a `custom` provenance entry or a counter, never text.
- Preserve opaque state verbatim: signature bytes are copied as-is and base64-encoded only at the Pi boundary. Thinking text is copied even though nothing here can decrypt or interpret it.
- Read-only on Antigravity: every database is read from a backup-API snapshot in a temp directory. The live store is never written, moved or locked.
- Append-only, collision-safe merging: the target path is derived from the conversation, every write appends after verifying the sha256 of what was written before, and no flag exists that would rewrite a session. A merge that races Pi's continuation produces a sibling branch rather than splicing two timelines. The session id is the conversation UUID.
- Complete tool pairing: every result is paired with a call. Calls that the store pruned are rebuilt from the result metadata plus the transcript rather than invented, and an orphan result only ever gets a clearly marked synthetic call. `toolResult.isError` follows the DB terminal state and a transcript `ERROR`/`CANCELED`, not a background task that is still `RUNNING` (241 such successes used to be mislabeled).
- Independent content checks: the produced session is compared both with the intermediate steps and with the separately produced transcript mirror (tool result text, user prompt, system notice, checkpoint summary, assistant text). A decoding bug that corrupts both sides equally is caught by this second pass.
- Binary tool output is copied through the transcript as UTF-8 with replacement for invalid byte sequences. The original bytes remain in `steps/<n>/output.txt`.
- `cwd` must exist: the workspace path is taken from the summary index, checked on disk, and only then written into the header (`cwdOriginal` records the original when a fallback was needed).
- A manifest per conversion counts conversions, drops, skipped media and subagent sessions, so nothing silently disappears.

## Validation

Every `convert`/`validate` runs seven checks (the `agy acp` one is optional):
- Structural audit - counts and totals against the source: user/assistant messages, tool calls and results, thinking blocks and their total characters, signature count and total bytes, compaction count and summary characters, images, tool-output references, checkpoint artifacts, and transcript retry records.
- Verbatim content lookup - each source string looked up in the produced file: user texts, assistant texts, thinking traces, tool-call name/argument/signature pairs (by call id), tool results and system notices, compaction summaries, and signature blobs compared as bytes.
- Transcript alignment - every migrated tool result, user prompt, system notice, assistant text and checkpoint summary is compared with the independent `transcript_full.jsonl` rendering. This is what exposed the Linux nested-payload corruption.
- Edit rendering - every changed edit result must carry `details.diff` and `details.patch`, and the old/new content must actually appear in the diff. This is what makes edit calls visible in Pi rather than only looking correct in JSONL.
- Child-session content - every task child is checked for its brief, its full task log, its `agy.subagent` provenance and its `parentSession`. Every non-empty nested conversation is checked against its converted parent.
- Pi round-trip - Pi's own `SessionManager` opens the file, `buildSessionContext()` is non-empty with sane `contextRoles`, no tool result is unpaired, entry ids are unique and parents resolve, compaction anchors resolve and summaries are not double-wrapped. With `--write-test` Pi also appends a message to a copy and re-opens it.
- `agy acp` cross-check (optional, local, no model calls) - the replay counts must match the database-derived events, or be reported as observations for compacted conversations.

Linux migration result (24 conversations, 3 empty): all 21 parent sessions and all 250 task children exist. The 21 parents contain 118 user messages, 3,502 assistant messages, 2,086 thinking blocks, 6,774 tool calls, 6,774 tool results, 291 system messages, 30 compactions, 2,336 signatures / 6,619,374 bytes, 4 media references, 3,882 full-output references, 974 edit diffs and 111 retry-error provenance entries. Content lookup verified 118 user texts, 288 assistant texts, 2,086 thinking traces, 6,774 call name/argument pairs, 7,065 result/system texts, 30 summaries and 2,336 signature blobs with zero misses.

Transcript alignment and the edit-diff content check passed, Pi loaded all 271 sessions (21 parents + 250 children) with zero JSON/pairing/anchor errors, the parent write test appended and reloaded successfully, and Pi's `listAll` discovery returned all 271 with the right ids, titles, cwds, message counts and parent links. The stored edit diff was also passed through Pi's own `renderDiff` (54 rendered lines for the first sample), confirming that the edit contents are displayable and not merely present in JSONL. The 271 installed files total 116,179,819 bytes (74,688,099 parent + 41,491,720 child), including 974 edit diffs. The largest parent is 31.0 MB and the largest child is 23.0 MB because full task logs and edit content are preserved.

The earlier Windows run (8 conversations, 274 child sessions) now holds 282 files totalling 25,232,704 bytes (23,687,978 parent + 1,544,726 child), the largest parent being 22.4 MB: 194 user and 1,946 assistant messages, 925 thinking traces (762,627 chars), 3,295 tool calls and results, 215 signatures (356,968 bytes), 850 edit diffs, 13 compactions and 758 referenced images. Re-running `convert --all` on those sessions adopted them, wrote an `.agy2pi.json` bookmark next to each, reported all 8 as `unchanged` with exit 0, and left every byte identical.

A merge test on the 5,769-step conversation appended a turn and left all 13 compaction anchors resolving, entry ids unique and parents intact (`contextMessages` 276 -> 277). The same test on the 147-step conversation appended a turn into 5 children's parent and produced `contextMessages` 147 -> 148. A simulated Pi continuation plus a new Antigravity turn produced `branched`: the new turn hung off the imported tip, the `agy.merge` note became the leaf, Pi's context stayed on its own branch, and `duplicateEntryIds` / `missingParents` were 0.

## Known limits and open questions

- Pruned planner payloads. Antigravity prunes older planner payloads but keeps tool results. In the largest Linux conversation 1,967 of 3,059 calls were rebuilt from result metadata plus the transcript's `tool_calls` entry. 50 more signatures were restored from `messages/*.json`. `source.link.recovered_calls` / `source.messages.signatures_recovered` report exactly how many, and arguments survive for all rebuilt calls.
- Signature availability. A signature exists only where the planner payload survived or the outbox repeated it (2,336 here). Calls without one stay unsigned, which Pi handles as an ordinary unsigned call.
- Empty and interrupted turns. This Linux store has zero empty user/planner/system/tool-result steps. There is one aborted planner message and 65 tool results marked `isError` (36 DB-error rows plus 19 transcript `ERROR` rows that kept a historical done status). Status `6`/`7` map to `isError` / `stopReason: "aborted"` or `"error"`. A background task that is merely `RUNNING` is not an error.
- User-less branches. Six top-level conversations and 15 non-empty nested/research conversations begin mid-conversation. The 15 nested ones now carry `header.parentSession` back to their converted parent. The six top-level ones legitimately have no parent. Pi accepts both, though such a session reads oddly in the selector because its first message is an assistant/system entry.
- Store version drift. `agy` stores no producer-version marker, and the Linux 1.5.x store nests user/tool/notice payloads differently from the earlier Windows store. Unknown step types fail closed into provenance entries. `validate` and `acp-check` catch structural drift early.
- Tool renaming is a judgement call - cosmetic for the mapped tools, lossless elsewhere. `--tool-rename none` keeps the original vocabulary.
- Binary tool output. Invalid UTF-8 in tool text becomes U+FFFD in the transcript-derived string. The original bytes remain in `steps/<n>/output.txt`, referenced from the tool result.
- Legacy transports are out of scope: only the modern `~/.gemini/antigravity-cli` store is read. Sessions from the older `pi-antigravity` OAuth client are not covered, and writing back into Antigravity is `session-migrate`'s job.
- Open: a live continuation test (same model to confirm signature replay, then another provider to confirm thinking degrades to text) still needs to be run manually with real quota. The user explicitly asked not to spend provider quota for this migration validation.

## Deliberately not migrated

Every drop below was checked against the live Linux store. None carries conversation content that is absent from the migrated sessions. The manifest and `validate` count the cases that can occur.

| Data | Count here | Why it is not a Pi message |
|---|---|---|
| conversations with zero steps | 3 (empty top-level conversations) | No turn, thinking, call or result exists. Creating an empty Pi session would add no history. There is no parent session to hang a provenance entry on. |
| superseded transcript records for a repeated `step_index` | 110 groups | `transcript_full.jsonl` is append-only across retries/replays. The latest record matches the DB step type and is used. Earlier copies are old attempts. Their `ERROR_MESSAGE` records are still preserved in full as `agy.transcriptError` (111 entries). |
| `f140.f1` generic-tool argument map | 4,807 results / 12,827 values | It repeats the already-migrated `toolCall.arguments`. 12,438 values compared equal and the sampled differences were JSON whitespace/escaping. It is used as a recovery source, not duplicated into Pi. |
| tool-result `error_details` | 36 rows | The same text is inside the transcript result content (for example "file does not exist"), which is migrated. |
| `messages/*.json` task-message content | 292 of 344 | The content is already in a migrated `step_type 101` system message. The remaining 52 are empty `stepPayload` user outbox copies, `read.json` read receipts, or orphan call records. 26 orphan calls (`invoke_subagent` / `send_message`) have no planner step to own them, but all 26 argument texts already appear in a migrated conversation step. Their ids/signatures are reported by `source.messages.message_calls_without_step`. |
| `messages/*.json` `stepPayload` user copies | 27 | Duplicates of the same user text in `step_type 14` (26 exact. The 27th is the same text with different surrounding whitespace). |
| `messages/read.json` | 1 file | Read receipts only (`uuid -> true`), no conversation content. |
| `gen_metadata` | 3,527 rows | Per-generation runtime metadata: response/session ids, model id, timestamps, retry/feature flags, system-prompt section names. The model, usage and timestamps that matter are already in the transcript and migrated. |
| `executor_metadata` | 255 rows | Antigravity's own system prompt, tool declarations, skills and feature flags. Pi builds its own prompt/tool loadout on continuation. Replaying Antigravity's harness prompt would corrupt that. |
| `conversation_summaries.raw_summary` | 24 rows | Picker cache duplicating title/preview/workspace. Its git/workspace data is preserved from `trajectory_metadata_blob` in `agy.migration`. |
| `annotations/*.pbtxt` | 6 files | Title-only annotations identical to `conversation_summaries.title`, already written as `session_info.name`. |
| `history.jsonl` | 305 records | Slash-command history (`/model`, `/settings`, ...), not conversation turns or prompts. |
| `implicit/*.pb` | 100 files | Antigravity implicit-state/UI blobs, not part of a conversation database and not referenced by any step. |
| app state (`settings.json`, `log/`, `cache/`, `builtin/`, `presence/`, `updater/`, `credentials`) | - | Client configuration and runtime state, never conversation content. Credentials are never read by this tool. |
| permissions, battle-mode state, UI render info, skill/flow registrations | battle table empty | These are UI/runtime permissions, not transcript content. Battle metadata is absent in this store. `gen_metadata`/`executor_metadata` (above) contain the runtime flags that did exist. |
| `f30` checkpoint counters and `f20.f11` counters | - | Internal token/step counters. Per-turn usage is migrated from the transcript, which is the authoritative model-facing value. |
| checkpoint wrapper body beyond the summary | 30 wrappers | The full wrapper (`# User Requests`, `<ADDITIONAL_METADATA>`, `# Conversation Logs` pointers) is preserved verbatim in `agy.checkpoint`. It is not injected into context because it is Antigravity resume scaffolding, not part of the conversation. |
| unchanged full tool outputs | 3,882 files / 56,989,106 bytes | Not inlined. Paths and sizes are in `toolResult.details.agy`. The bytes stay in the Antigravity store, exactly like reference-mode images. |
| `transcript.jsonl` (non-full) | same records as full minus thinking | A strict subset of `transcript_full.jsonl` in this store. Nothing unique. |

The following are deliberately not dropped: thinking text, thought signatures (including 50 recovered from the outbox), tool call arguments, tool result text, system notices, quota/error notices with detail/code, all 30 compaction summaries, all 974 edit diffs (agy `FileEdit` line lists plus call-argument fallback) and 6 artifact references, all 250 task logs (largest 23 MB, no truncation here), all 4 images, and all error/retry diagnostics (111 `agy.transcriptError` entries).

## How the format was established

All of it came from read-only probing of the local store and the local CLI on Windows and Linux, then cross-checked against real data: dump the SQLite schema, decode `steps.step_payload` field by field, compare with `transcript_full.jsonl` per step index, read `conversation_summaries.db` for titles/workspaces/lineage, inspect `brain/.../messages/*.json` for the tool-call metadata, and replay conversations through `agy acp` (`initialize` -> `session/list` -> `session/load`, counting `session/update` notifications) as an independent view. The resulting field map is the table in "Source format" above. The reader in `src/agy2pi/reader.py` is the executable version of it, and `tests/fixture.py` builds a synthetic store from the same map so the format knowledge is testable without any real transcript.

Evidence worth keeping:
- Step 5 of `13b32b7b...` (Windows): `f20.f3` = 308-char thinking text, `f20.f7` = one `run_command` call whose `f7` subfield is a 1,821-byte opaque blob - the encrypted thought signature, mirrored by `sourceMetadata.tool.toolCall.thinkingSignature` in `messages/b4788356....json`.
- Linux `faff94ad...`: 4,834 DB steps. User payloads at indexes 0 and elsewhere keep only `f19.f3`, a one-field wrapper `0a <len> <text>`. Decoding the wrapper itself produced prompts prefixed with framing bytes until the Linux pass unwrapped it. Tool results use the newer nested `f140.f2.f3.f10.f3.f4` envelope rather than `f140.f2.f1`. `transcript_full.jsonl` has 111 retry records (`ERROR_MESSAGE` or `error` on a normal record), including 9 records that share a step index with the successful retry.
- Linux checkpoints: 30 `step_type 23` rows across 6 conversations. `faff94ad` has 16, including index 3338 carrying `f30.f14` artifact refs to `ggtensile_refactor_plan.md` (23,975 bytes) and later `ggtensile_asm_primitives_plan.md` (7,205 bytes). The 16 summaries total 155k+ characters. Only the newest DB checkpoint retained its payload on the Windows store, so the transcript's `<summary>` is the fallback.
- Windows checkpoints of `680f50a7...`: step type `23` at indexes 310, 838, 1270, 1679, 2073, 2588, 3021, 3522, 3857, 4278, 4730, 5087, 5494. Each is followed by a planner step and preceded by a tool result, system message or user turn. Only index 5494 kept its DB payload, all 13 kept a transcript `CHECKPOINT` record with a `<summary>` of 13.2k-22.4k chars (for example 2,931 input / 512,596 cache-read / 5,403 output tokens at index 5494).
- Compaction behaviour of Pi itself, verified in `dist/core/compaction` and by real `compaction` entries on this machine: `createCompactionSummaryMessage(summary, tokensBefore, timestamp)`, the `"The conversation history before this point was compacted into the following summary:\n\n<summary>\n"` wrapper, the requirement that `firstKeptEntryId` be a real entry, and the rule that repeated compaction starts at the previous kept boundary.

## Pi references used

- `docs/session-format.md` - v3 JSONL header, entry types (`message`, `model_change`, `thinking_level_change`, `session_info`, `custom`, `custom_message`, `compaction`, `label`), tree rules, `buildSessionContext()` semantics, file naming.
- `docs/message-types.md` - `TextContent.textSignature`, `ThinkingContent.thinkingSignature` / `redacted`, `ToolCall.thoughtSignature`, `Usage`.
- `docs/compaction.md` - compaction entry structure, cut-point rules, split user-message spans, summary format.
- `@earendil-works/pi-ai/dist/api/transform-messages.js` and `google-shared.js` - the cross-model policy imported thinking flows through (same model keeps signatures. Different model converts thinking to text, drops redacted blocks, strips signatures) and the base64 validation Pi applies to Gemini thought signatures.
- `examples/extensions/subagent/` - Pi's idiomatic subagent: a tool that spawns its own session, which is what the child sessions mirror.
