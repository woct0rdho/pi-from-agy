"""agy2pi command line: list, convert, verify, audit, acp-check, validate."""

import argparse
import json
import sys
from pathlib import Path

from . import acp, store, validate, verify
from .conversation import list_conversations, load_conversation
from .model import Conversation
from .pi_writer import session_file_path, write_session
from .subagents import collect_tasks, subagent_manifest, write_subagent_sessions

DEFAULT_OUT = Path.home() / ".pi" / "agent" / "sessions"


def _print(payload, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    if isinstance(payload, list):
        for row in payload:
            print(
                f"{row['conversation_id'][:8]}  steps={row['steps']:<6} "
                f"title={(row['title'] or '-')[:44]:<44} cwd={(row['cwd'] or '-')}"
            )
        return
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def cmd_list(args) -> int:
    rows = list_conversations(args.store)
    if args.json:
        _print(rows, True)
    else:
        _print(rows, False)
    return 0


def _load(conversation_id: str, args) -> Conversation:
    conversation, stats = load_conversation(conversation_id, args.store)
    if args.json:
        print(json.dumps({"load": stats}, ensure_ascii=False), file=sys.stderr)
    return conversation


def cmd_convert(args) -> int:
    out_dir = Path(args.out).expanduser()
    targets = (
        [row["conversation_id"] for row in list_conversations(args.store)]
        if args.all
        else [args.conversation]
    )
    if not targets or targets == [None]:
        print("error: pass a conversation id or --all", file=sys.stderr)
        return 2

    results = []
    failures = 0
    for conversation_id in targets:
        try:
            conversation = _load(conversation_id, args)
        except (FileNotFoundError, RuntimeError) as exc:
            results.append({"conversation_id": conversation_id, "ok": False, "error": str(exc)})
            failures += 1
            continue
        if not conversation.steps:
            results.append(
                {
                    "conversation_id": conversation_id,
                    "ok": True,
                    "skipped": "no steps recorded in the Antigravity store",
                }
            )
            continue

        planned = session_file_path(out_dir, conversation)
        if args.dry_run:
            results.append(
                {
                    "conversation_id": conversation_id,
                    "ok": True,
                    "dryRun": True,
                    "wouldWrite": str(planned),
                    "steps": len(conversation.steps),
                }
            )
            continue

        try:
            written = write_session(
                conversation,
                out_dir,
                rename_tools=args.tool_rename == "pi",
                max_image_bytes=args.max_image_bytes,
                image_mode=args.images,
                overwrite=args.overwrite,
            )
        except FileExistsError as exc:
            results.append({"conversation_id": conversation_id, "ok": False, "error": str(exc)})
            failures += 1
            continue

        counters = written.counters
        subagent_files: list[Path] = []
        tasks = []
        if args.subagents == "on":
            task_paths = store.task_logs(store.store_root(str(args.store) if args.store else None), conversation_id)
            tasks = collect_tasks(conversation, task_paths, counters)
            subagent_files = write_subagent_sessions(
                conversation, tasks, written.path, counters, overwrite=args.overwrite
            )

        audit_result = verify.audit(
            conversation,
            written.path,
            written.written,
            skipped_images=written.skipped_images,
            expect_images=written.written.get("images", 0),
        )
        load = verify.pi_load(written.path, args.pi_module, write_test=args.write_test)
        pi_problems = verify.compare_with_pi(audit_result, load.report) if load.ok else []
        if not load.ok:
            pi_problems = [f"Pi could not load the session: {load.error}"]

        entry = {
            "conversation_id": conversation_id,
            "title": conversation.title,
            "ok": audit_result.ok and not pi_problems,
            "session": str(written.path),
            "steps": len(conversation.steps),
            "written": written.written,
            "counters": counters.as_dict(),
            "skippedImages": {
                "count": len(written.skipped_images),
                "sample": written.skipped_images[:10],
            },
            "audit": audit_result.as_dict(),
            "pi": {
                "ok": load.ok,
                "problems": pi_problems,
                "report": load.report,
            },
            "subagents": subagent_manifest(tasks, subagent_files),
        }
        if written.skipped_images:
            sidecar = written.path.with_suffix(".skipped-images.json")
            sidecar.write_text(
                json.dumps(written.skipped_images, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            entry["skippedImages"]["sidecar"] = str(sidecar)
        if args.acp_check:
            replay = acp.replay(conversation_id, conversation.cwd)
            entry["acp"] = {
                "ok": replay.ok,
                "kinds": replay.kinds,
                "problems": acp.compare_problems(replay, conversation), "observations": acp.compare_observations(replay, conversation),
            }
            if entry["acp"]["problems"]:
                entry["ok"] = False
        if not entry["ok"]:
            failures += 1
        results.append(entry)

    _print(results if len(results) > 1 or args.json else results[0], args.json)
    if getattr(args, "manifest", None):
        manifest_path = Path(args.manifest).expanduser()
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(results if len(results) > 1 else results[0], indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return 0 if failures == 0 else 1


def cmd_verify(args) -> int:
    path = Path(args.session).expanduser()
    if not path.exists():
        print(f"error: no such session file: {path}", file=sys.stderr)
        return 2
    inventory = verify.session_inventory(path)
    load = verify.pi_load(path, args.pi_module, write_test=args.write_test)
    payload = {"session": str(path), "jsonl": inventory, "pi": {"ok": load.ok, "error": load.error, "report": load.report}}
    if load.ok:
        fake_audit = verify.Audit(ok=True, session=inventory)
        payload["pi"]["problems"] = verify.compare_with_pi(fake_audit, load.report)
    _print(payload, True)
    return 0 if load.ok else 1


def cmd_audit(args) -> int:
    conversation = _load(args.conversation, args)
    path = Path(args.session).expanduser() if args.session else session_file_path(
        Path(args.out).expanduser(), conversation
    )
    if not path.exists():
        print(f"error: no converted session at {path}", file=sys.stderr)
        return 2
    existing = verify.session_inventory(path)
    source_images = verify.source_inventory(conversation)["images"]
    expect_inline = max(0, source_images - existing["images_referenced"])
    result = verify.audit(conversation, path, None, expect_images=expect_inline)
    load = verify.pi_load(path, args.pi_module)
    if load.ok:
        result.problems.extend(verify.compare_with_pi(result, load.report))
        result.ok = not result.problems
    payload = result.as_dict()
    payload["pi"] = {"ok": load.ok, "error": load.error, "report": load.report}
    _print(payload, True)
    return 0 if result.ok else 1


def cmd_acp_check(args) -> int:
    conversation = _load(args.conversation, args)
    replay = acp.replay(args.conversation, conversation.cwd, args.binary)
    payload = {
        "conversation_id": args.conversation,
        "ok": replay.ok,
        "kinds": replay.kinds,
        "total": replay.total,
        "problems": acp.compare_problems(replay, conversation), "observations": acp.compare_observations(replay, conversation),
    }
    _print(payload, True)
    return 0 if replay.ok and not payload["problems"] else 1


def cmd_validate(args) -> int:
    """Convert into a scratch directory and run every check against the result."""
    import tempfile

    targets = (
        [row["conversation_id"] for row in list_conversations(args.store)]
        if args.all
        else [args.conversation]
    )
    if not targets or targets == [None]:
        print("error: pass a conversation id or --all", file=sys.stderr)
        return 2

    results = []
    failures = 0
    scratch = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="agy2pi-validate-"))
    for conversation_id in targets:
        try:
            conversation = _load(conversation_id, args)
        except (FileNotFoundError, RuntimeError) as exc:
            results.append({"conversation_id": conversation_id, "ok": False, "error": str(exc)})
            failures += 1
            continue
        if not conversation.steps:
            results.append({"conversation_id": conversation_id, "ok": False, "error": "no steps recorded"})
            failures += 1
            continue

        written = write_session(
            conversation,
            scratch,
            rename_tools=args.tool_rename == "pi",
            max_image_bytes=args.max_image_bytes,
            image_mode=args.images,
            overwrite=True,
        )
        counters = written.counters
        task_paths = store.task_logs(store.store_root(str(args.store) if args.store else None), conversation_id)
        tasks = collect_tasks(conversation, task_paths, counters)
        children = write_subagent_sessions(conversation, tasks, written.path, counters, overwrite=True)

        audit_result = verify.audit(
            conversation,
            written.path,
            written.written,
            skipped_images=written.skipped_images,
            expect_images=written.written.get("images", 0),
        )
        content = validate.check_content(conversation, written.path, rename_tools=args.tool_rename == "pi")
        load = verify.pi_load(written.path, args.pi_module, write_test=True)
        pi_problems = verify.compare_with_pi(audit_result, load.report) if load.ok else [f"Pi load failed: {load.error}"]
        child_problems = validate.check_subagent_children(children)
        child_loads = []
        for child in children[: args.child_limit]:
            child_load = verify.pi_load(child, args.pi_module)
            child_loads.append({"session": str(child), "ok": child_load.ok, "error": child_load.error})
            if not child_load.ok:
                child_problems.append(f"child session did not load: {child.name}")

        acp_result = None
        if args.acp_check:
            replay = acp.replay(conversation_id, conversation.cwd)
            acp_result = {"ok": replay.ok, "kinds": replay.kinds, "problems": acp.compare_problems(replay, conversation), "observations": acp.compare_observations(replay, conversation)}

        ok = (
            audit_result.ok
            and content.ok
            and load.ok
            and not pi_problems
            and not child_problems
            and (acp_result is None or not acp_result["problems"])
        )
        if not ok:
            failures += 1
        results.append(
            {
                "conversation_id": conversation_id,
                "title": conversation.title,
                "ok": ok,
                "session": str(written.path),
                "bytes": written.path.stat().st_size,
                "written": written.written,
                "counters": counters.as_dict(),
                "audit": {"ok": audit_result.ok, "problems": audit_result.problems, "source": audit_result.source, "session": audit_result.session},
                "content": content.as_dict(),
                "pi": {"ok": load.ok, "problems": pi_problems, "contextMessages": (load.report or {}).get("contextMessages"), "writeTest": (load.report or {}).get("writeTest"), "report": load.report},
                "subagents": {"count": len(children), "problems": child_problems, "childLoads": child_loads},
                "acp": acp_result,
            }
        )

    payload = results if len(results) > 1 else results[0]
    if getattr(args, "manifest", None):
        manifest_path = Path(args.manifest).expanduser()
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    _print(payload, True)
    return 0 if failures == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agy2pi", description=__doc__)
    parser.add_argument("--store", help="Antigravity CLI store root (default ~/.gemini/antigravity-cli)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")

    # Every subcommand accepts the global flags in either position.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--store", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    sub = parser.add_subparsers(dest="command", required=True)

    listing = sub.add_parser("list", parents=[common], help="list conversations in the store")
    listing.set_defaults(func=cmd_list)

    convert = sub.add_parser("convert", parents=[common], help="convert one conversation (or --all) into a Pi session")
    convert.add_argument("conversation", nargs="?", help="conversation id")
    convert.add_argument("--all", action="store_true", help="convert every conversation")
    convert.add_argument("--out", default=str(DEFAULT_OUT), help="Pi sessions directory")
    convert.add_argument("--dry-run", action="store_true")
    convert.add_argument("--overwrite", action="store_true")
    convert.add_argument("--subagents", choices=("on", "off"), default="on")
    convert.add_argument("--tool-rename", choices=("pi", "none"), default="pi")
    convert.add_argument("--max-image-bytes", type=int, default=4 * 1024 * 1024)
    convert.add_argument("--images", choices=("reference", "inline", "skip"), default="reference", help="how to carry step media")
    convert.add_argument("--acp-check", action="store_true", help="also cross-check against `agy acp`")
    convert.add_argument("--pi-module", help="path to pi-coding-agent dist/core")
    convert.add_argument("--write-test", action="store_true", help="also append+reopen on a copy")
    convert.add_argument("--manifest", help="write the full conversion manifest (JSON) to this path")
    convert.set_defaults(func=cmd_convert)

    verifier = sub.add_parser("verify", parents=[common], help="load a session with Pi's own SessionManager")
    verifier.add_argument("session")
    verifier.add_argument("--pi-module")
    verifier.add_argument("--write-test", action="store_true", help="append a message to a copy and re-open it")
    verifier.set_defaults(func=cmd_verify)

    auditor = sub.add_parser("audit", parents=[common], help="compare a source conversation with its converted session")
    auditor.add_argument("conversation")
    auditor.add_argument("--session", help="converted session path (default: derived)")
    auditor.add_argument("--out", default=str(DEFAULT_OUT))
    auditor.add_argument("--pi-module")
    auditor.set_defaults(func=cmd_audit)

    checker = sub.add_parser("acp-check", parents=[common], help="compare DB-derived counts with an `agy acp` replay")
    checker.add_argument("conversation")
    checker.add_argument("--binary", help="agy binary (default: PATH)")
    checker.set_defaults(func=cmd_acp_check)

    validator = sub.add_parser("validate", parents=[common], help="convert to a scratch dir and run every check")
    validator.add_argument("conversation", nargs="?")
    validator.add_argument("--all", action="store_true")
    validator.add_argument("--out", help="scratch directory (default: a temp dir)")
    validator.add_argument("--tool-rename", choices=("pi", "none"), default="pi")
    validator.add_argument("--max-image-bytes", type=int, default=4 * 1024 * 1024)
    validator.add_argument("--images", choices=("reference", "inline", "skip"), default="reference")
    validator.add_argument("--acp-check", action="store_true")
    validator.add_argument("--pi-module")
    validator.add_argument("--child-limit", type=int, default=3, help="child sessions to load-test")
    validator.add_argument("--manifest")
    validator.set_defaults(func=cmd_validate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
