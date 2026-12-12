// Load a Pi session with Pi's own SessionManager and report what the model would see.
// Usage: node pi_verify.mjs <session.jsonl> [moduleRoot]
// Prints a single JSON object. Exits non-zero when the session cannot be loaded.

import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

const sessionPath = process.argv[2];
const moduleRoot = process.argv[3];
if (!sessionPath) {
  console.error("usage: node pi_verify.mjs <session.jsonl> [moduleRoot]");
  process.exit(2);
}

function resolveSessionManager() {
  const candidates = [];
  if (moduleRoot) candidates.push(join(moduleRoot, "session-manager.js"));
  candidates.push(
    // Fall back to whichever copy of the coding agent is installed next to this script.
    ...(process.env.PI_SESSION_MANAGER ? [process.env.PI_SESSION_MANAGER] : []),
  );
  for (const candidate of candidates) {
    try {
      if (!existsSync(candidate)) continue;
      return { url: pathToFileURL(candidate).href, path: candidate };
    } catch {
      // keep looking
    }
  }
  throw new Error(
    `SessionManager module not found. Tried: ${candidates.join(", ")}. Pass the dist/core directory as argv[3]`,
  );
}

const { url, path: modulePath } = resolveSessionManager();
const mod = await import(url);
const SessionManager = mod.SessionManager;
if (!SessionManager) throw new Error("SessionManager export missing");

// The recorded cwd may no longer exist. Pi needs a real directory to open against.
const cwd = dirname(sessionPath);
const manager = SessionManager.open(sessionPath, undefined, cwd);

const entries = manager.getEntries();
const branch = manager.getBranch();
const context = manager.buildSessionContext();
const messages = context.messages ?? [];

const count = (list, key) => {
  const out = {};
  for (const item of list) {
    const value = typeof key === "function" ? key(item) : item[key];
    out[value] = (out[value] ?? 0) + 1;
  }
  return out;
};

const entryTypes = count(entries, "type");
const contextRoles = count(messages, "role");

let duplicateEntryIds = 0;
let missingParents = 0;
const entryIds = new Set();
for (const entry of entries) {
  if (!entry.id) continue;
  if (entryIds.has(entry.id)) duplicateEntryIds += 1;
  entryIds.add(entry.id);
}
for (const entry of entries) {
  if (entry.parentId && !entryIds.has(entry.parentId)) missingParents += 1;
}

let piVersion = null;
try {
  const packageJson = join(dirname(dirname(dirname(modulePath))), "package.json");
  piVersion = JSON.parse(readFileSync(packageJson, "utf8")).version ?? null;
} catch {
  // Not fatal: only used in the report.
}

let thinkingBlocks = 0;
let thinkingEmptyText = 0;
let thinkingWithSignature = 0;
let thinkingSignatureBytes = 0;
let textBlocks = 0;
let textWithSignature = 0;
let toolCalls = 0;
let toolCallsWithSignature = 0;
let toolCallSignatureBytes = 0;
let assistantMessages = 0;
let usageTotals = { input: 0, output: 0, cacheRead: 0, totalTokens: 0 };

for (const entry of entries) {
  if (entry.type !== "message") continue;
  const message = entry.message;
  if (message.role === "assistant") {
    assistantMessages += 1;
    if (message.usage) {
      usageTotals.input += message.usage.input ?? 0;
      usageTotals.output += message.usage.output ?? 0;
      usageTotals.cacheRead += message.usage.cacheRead ?? 0;
      usageTotals.totalTokens += message.usage.totalTokens ?? 0;
    }
    for (const block of message.content ?? []) {
      if (block.type === "thinking") {
        thinkingBlocks += 1;
        if (!block.thinking || block.thinking.trim() === "") thinkingEmptyText += 1;
        if (typeof block.thinkingSignature === "string" && block.thinkingSignature.length > 0) {
          thinkingWithSignature += 1;
          thinkingSignatureBytes += Buffer.from(block.thinkingSignature, "base64").length;
        }
      } else if (block.type === "text") {
        textBlocks += 1;
        if (typeof block.textSignature === "string" && block.textSignature.length > 0) textWithSignature += 1;
      } else if (block.type === "toolCall") {
        toolCalls += 1;
        if (typeof block.thoughtSignature === "string" && block.thoughtSignature.length > 0) {
          toolCallsWithSignature += 1;
          toolCallSignatureBytes += Buffer.from(block.thoughtSignature, "base64").length;
        }
      }
    }
  }
}

// Every toolResult must answer a toolCall on the same branch.
const callIds = new Set();
let unpairedResults = 0;
let resultsSeen = 0;
for (const entry of branch) {
  if (entry.type !== "message") continue;
  const message = entry.message;
  if (message.role === "assistant") {
    for (const block of message.content ?? []) {
      if (block.type === "toolCall") callIds.add(block.id);
    }
  } else if (message.role === "toolResult") {
    resultsSeen += 1;
    if (!callIds.has(message.toolCallId)) unpairedResults += 1;
  }
}

const compactions = entries
  .filter((entry) => entry.type === "compaction")
  .map((entry) => ({
    id: entry.id,
    summaryChars: (entry.summary ?? "").length,
    tokensBefore: entry.tokensBefore,
    fromHook: entry.fromHook ?? null,
    firstKeptEntryId: entry.firstKeptEntryId,
    firstKeptResolves: Boolean(manager.getEntry(entry.firstKeptEntryId)),
    summaryStartsWithSummaryTag: (entry.summary ?? "").trimStart().startsWith("<summary>"),
    details: entry.details ?? null,
  }));

const contextCompactionSummaries = messages.filter((message) => message.role === "compactionSummary").length;
const branchSummaries = messages.filter((message) => message.role === "branchSummary").length;
const customMessages = messages.filter((message) => message.role === "custom").length;

const raw = readFileSync(sessionPath, "utf8").split("\n").filter((line) => line.trim());
let jsonErrors = 0;
for (const line of raw) {
  try {
    JSON.parse(line);
  } catch {
    jsonErrors += 1;
  }
}

// Optional: prove Pi can keep writing to the converted session (on a throwaway copy).
let writeTest = null;
if (process.argv.includes("--write-test")) {
  const os = await import("node:os");
  const fs = await import("node:fs");
  const tmpDir = fs.mkdtempSync(join(os.tmpdir(), "agy2pi-write-"));
  const copy = join(tmpDir, "session.jsonl");
  fs.copyFileSync(sessionPath, copy);
  try {
    const writer = SessionManager.open(copy, undefined, cwd);
    writer.appendMessage({ role: "user", content: "agy2pi write test", timestamp: Date.now() });
    const reread = SessionManager.open(copy, undefined, cwd);
    const rereadEntries = reread.getEntries();
    const last = rereadEntries[rereadEntries.length - 1];
    writeTest = {
      ok: last?.type === "message" && last.message?.content === "agy2pi write test",
      entriesAfterAppend: rereadEntries.length,
      contextAfterAppend: reread.buildSessionContext().messages.length,
    };
  } catch (error) {
    writeTest = { ok: false, error: error instanceof Error ? error.message : String(error) };
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

process.stdout.write(
  JSON.stringify(
    {
      sessionFile: sessionPath,
      sessionId: manager.getSessionId(),
      sessionName: manager.getSessionName() ?? null,
      piVersion,
      header: manager.getHeader(),
      lines: raw.length,
      jsonErrors,
      duplicateEntryIds,
      missingParents,
      entries: entries.length,
      entryTypes,
      branchEntries: branch.length,
      contextMessages: messages.length,
      contextRoles,
      contextCompactionSummaries,
      branchSummaries,
      customMessages,
      assistantMessages,
      thinkingBlocks,
      thinkingEmptyText,
      thinkingWithSignature,
      thinkingSignatureBytes,
      textBlocks,
      textWithSignature,
      toolCalls,
      toolCallsWithSignature,
      toolCallSignatureBytes,
      toolResults: resultsSeen,
      unpairedResults,
      compactions,
      usageTotals,
      writeTest,
    },
    null,
    2,
  ) + "\n",
);
