#!/usr/bin/env python3
"""Berlioz: organise and build music books written in Typst and LilyPond.

  berlioz new FOLDER [--title "My Book"]   start a book from the template
  berlioz build [--open] [--force]         engrave changed music, then make the PDF
  berlioz status                           where was I? outline, checklist, notes
  berlioz note "text"                      add a dated line to notes.md

Run the commands inside the book folder (or any folder below it).
"""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
from pathlib import Path

import berlioz_core as core


def _say(msg: str) -> None:
    print(msg, flush=True)


def cmd_new(args) -> int:
    dest = core.new_book(Path(args.folder), args.title)
    _say(f"New book in {dest}.")
    _say(f"Next: cd {dest} && berlioz build --open")
    return 0


def cmd_build(args) -> int:
    root = core.find_root(Path.cwd())
    res = core.build(root, force_music=args.force, progress=_say)

    if res.music and not any(m.compiled for m in res.music):
        _say("Music is up to date.")
    for line in res.typst_messages:
        _say(line)

    if not res.ok:
        _say("\nBuild failed. Fix the problem above and run `berlioz build` again.")
        return 1
    _say(f"PDF ready: {res.pdf.relative_to(root)}")
    if args.open:
        subprocess.Popen(["xdg-open" if sys.platform.startswith("linux") else "open", str(res.pdf)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


def cmd_status(args) -> int:
    root = core.find_root(Path.cwd())
    book = core.load_book(root)
    _say(f"{book.title}  ({root})\n")

    def mark(status: str) -> str:
        return core.STATUS_MARK.get(status, "?") if status else " "

    def line(indent: str, status: str, label: str, notes: str) -> None:
        tail = f"  [{status}]" if status else ""
        _say(f"{indent}{mark(status)} {label}{tail}")
        if notes:
            _say(f"{indent}    ↳ {notes}")

    _say("Outline")
    for it in book.items:
        if it.kind == "contents":
            _say("  ≡ Contents page")
        elif it.kind == "page":
            line("  ", it.status, it.title or it.file, it.notes)
        else:
            line("  ", it.status, f"Chapter: {it.title}", it.notes)
            for p in it.pages:
                line("      ", p.status, p.title or p.file, p.notes)
    _say("  Key: " + "  ".join(f"{core.STATUS_MARK[s]} {s}" for s in core.STATUSES))

    if book.checklist:
        done = sum(1 for c in book.checklist if c.get("done"))
        _say(f"\nChecklist ({done}/{len(book.checklist)} done)")
        for c in book.checklist:
            _say(f"  [{'x' if c.get('done') else ' '}] {c.get('task', '?')}")

    problems = core.check_book(book)
    if problems:
        _say("\nThings to look at")
        for p in problems:
            _say(f"  ! {p}")

    when = core.last_build_time(root)
    _say("\nLast build: " + (when.strftime("%Y-%m-%d %H:%M") if when else "never"))
    changed = core.changed_since_build(root)
    if changed:
        _say("Changed since then:")
        for f in changed[:15]:
            _say(f"  {f}")
        if len(changed) > 15:
            _say(f"  …and {len(changed) - 15} more")

    notes = core.recent_notes(root)
    if notes:
        _say("\nRecent notes")
        for n in notes:
            _say(f"  {n}")
    return 0


def cmd_note(args) -> int:
    root = core.find_root(Path.cwd())
    core.add_note(root, " ".join(args.text))
    _say(f"Added to {core.NOTES}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="berlioz", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("new", help="start a book from the template")
    p.add_argument("folder")
    p.add_argument("--title")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("build", help="engrave changed music, then make the PDF")
    p.add_argument("--open", action="store_true", help="open the PDF when done")
    p.add_argument("--force", action="store_true", help="re-engrave all music")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("status", help="outline, checklist, problems and recent notes")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("note", help="add a dated line to notes.md")
    p.add_argument("text", nargs="+")
    p.set_defaults(func=cmd_note)

    if hasattr(signal, "SIGPIPE"):  # quiet exit when piped into `head`
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except core.BerliozError as e:
        print(f"berlioz: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
