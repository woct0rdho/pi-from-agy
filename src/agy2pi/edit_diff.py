"""Build Pi's edit-tool display diff for a migrated edit call.

Pi's edit renderer shows the diff stored in `ToolResultMessage.details.diff`. A live
Pi run gets that diff from `generateEditDiff`. A migrated session has no file snapshot
from the moment of the edit, so use the recorded `oldText`/`newText` blocks instead.
The display format is Pi's: `-<line> text`, `+<line> text`, ` <line> text`.
"""

import difflib
import re
from typing import Any

START_LINE_PATTERN = re.compile(r"starting at line (\d+)")
MIN_LINE_NUMBER_WIDTH = 4


def start_line_from_result(text: str | None, edit_count: int) -> int:
    """Use the recorded start line only when it belongs to a single edit."""
    if edit_count != 1 or not text:
        return 1
    match = START_LINE_PATTERN.search(text)
    return int(match.group(1)) if match else 1


def _split(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def build_edit_diff(
    edits: list[dict[str, Any]], path: str, start_line: int = 1
) -> tuple[str, str, int | None]:
    """Return (display diff, unified patch, first changed line in the new file)."""
    old_blocks: list[list[str]] = []
    new_blocks: list[list[str]] = []
    for edit in edits:
        old_text = edit.get("oldText")
        new_text = edit.get("newText")
        old_blocks.append(_split(old_text if isinstance(old_text, str) else ""))
        new_blocks.append(_split(new_text if isinstance(new_text, str) else ""))

    max_lines = max(
        [len(block) for block in old_blocks + new_blocks] or [1]
    )
    width = max(MIN_LINE_NUMBER_WIDTH, len(str(max_lines + start_line)))
    skip = f" {' ' * width} ..."
    display: list[str] = []
    patches: list[str] = []
    first_changed: int | None = None
    changed = False

    for index, (old_lines, new_lines) in enumerate(zip(old_blocks, new_blocks)):
        if index:
            display.append(skip)
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
            if tag == "equal":
                for offset, line in enumerate(old_lines[old_start:old_end]):
                    display.append(f" {start_line + old_start + offset:>{width}} {line}")
                continue
            changed = True
            if first_changed is None:
                first_changed = start_line + new_start
            for offset, line in enumerate(old_lines[old_start:old_end]):
                display.append(f"-{start_line + old_start + offset:>{width}} {line}")
            for offset, line in enumerate(new_lines[new_start:new_end]):
                display.append(f"+{start_line + new_start + offset:>{width}} {line}")
        patches.append(
            "\n".join(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=path,
                    tofile=path,
                    lineterm="",
                    n=3,
                )
            )
        )

    if not changed:
        return "", "", None
    return "\n".join(display), "\n".join(patches).strip(), first_changed


def render_file_edits(file_edits: list[dict[str, Any]]) -> tuple[str, str, int | None]:
    """Render agy's recorded FileEdit line list in Pi's diff display format."""
    display: list[str] = []
    patches: list[str] = []
    first_changed: int | None = None
    changed = False
    width = MIN_LINE_NUMBER_WIDTH
    for entry in file_edits:
        for line in entry.get("lines") or []:
            width = max(width, len(str(int(entry.get("lineCount") or 0))))
    skip = f" {' ' * width} ..."

    for index, entry in enumerate(file_edits):
        if index:
            display.append(skip)
        old_lines: list[str] = []
        new_lines: list[str] = []
        numbered: list[tuple[int, str, int, int]] = []
        old_number = 1
        new_number = 1
        for line in entry.get("lines") or []:
            text = line.get("text") or ""
            kind = line.get("type")
            numbered.append((kind, text, old_number, new_number))
            if kind == 3:
                old_lines.append(text)
                new_lines.append(text)
                old_number += 1
                new_number += 1
            elif kind == 1:
                new_lines.append(text)
                new_number += 1
            elif kind == 2:
                old_lines.append(text)
                old_number += 1

        changed_indexes = [i for i, (kind, _text, _old, _new) in enumerate(numbered) if kind in (1, 2)]
        keep: set[int] = set()
        for change in changed_indexes:
            keep.update(range(max(0, change - 4), min(len(numbered), change + 5)))
        last_output = -1
        for index, (kind, text, old_no, new_no) in enumerate(numbered):
            if index not in keep:
                continue
            if last_output != -1 and index > last_output + 1:
                display.append(skip)
            if kind == 3:
                display.append(f" {old_no:>{width}} {text}")
            elif kind == 1:
                changed = True
                if first_changed is None:
                    first_changed = new_no
                display.append(f"+{new_no:>{width}} {text}")
            elif kind == 2:
                changed = True
                if first_changed is None:
                    first_changed = new_no
                display.append(f"-{old_no:>{width}} {text}")
            last_output = index
        path = entry.get("path") or ""
        patches.append(
            "\n".join(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=path,
                    tofile=path,
                    lineterm="",
                    n=3,
                )
            )
        )

    if not changed:
        return "", "", None
    return "\n".join(display), "\n".join(patches).strip(), first_changed


def edits_have_change(file_edits: list[dict[str, Any]], edits: list[dict[str, Any]] | None) -> bool:
    """True when the recorded FileEdit or fallback edit list changes content."""
    if any(
        line.get("type") in (1, 2)
        for entry in file_edits
        for line in entry.get("lines") or []
    ):
        return True
    return any(
        isinstance(edit, dict) and edit.get("oldText") != edit.get("newText")
        for edit in edits or []
    )
