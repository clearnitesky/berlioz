"""Core logic for Berlioz: read a book project, compile its music, build the PDF.

The command line (berlioz.py) and the desktop app use this module, so both
behave the same way. It needs only the Python standard library, plus the
`lilypond` and `typst` programs on the PATH.
"""

from __future__ import annotations

import concurrent.futures
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

MANIFEST = "book.toml"
NOTES = "notes.md"
BUILD = "build"
MUSIC_SRC = "music"
STYLE_DIR = "style"

# Status values, in order of progress. Anything else is shown as typed.
STATUSES = ["idea", "draft", "written", "proofed", "done"]
STATUS_MARK = {"idea": "·", "draft": "○", "written": "◐", "proofed": "◕", "done": "●"}

TEMPLATE_DIR = Path(__file__).resolve().parent / "template"


class BerliozError(Exception):
    """A problem to report to the user in plain words (no traceback)."""


# --------------------------------------------------------------------------
# The book manifest
# --------------------------------------------------------------------------

@dataclass
class Item:
    """One entry in the book: a page file, the contents page or a chapter."""
    kind: str                 # "page", "contents" or "chapter"
    title: str = ""
    file: str = ""
    status: str = ""
    notes: str = ""
    pages: list["Item"] = field(default_factory=list)  # chapters only


@dataclass
class Book:
    root: Path
    info: dict
    items: list[Item]
    checklist: list[dict]

    @property
    def title(self) -> str:
        return self.info.get("title", "Untitled book")

    @property
    def pdf_name(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", self.title.lower()).strip("-")
        return (slug or "book") + ".pdf"

    @property
    def pdf_path(self) -> Path:
        return self.root / BUILD / self.pdf_name

    def page_files(self) -> list[str]:
        out = []
        for it in self.items:
            if it.kind == "page":
                out.append(it.file)
            elif it.kind == "chapter":
                out.extend(p.file for p in it.pages)
        return out


def find_root(start: Path) -> Path:
    """Find the book folder: `start` or the nearest parent with a book.toml."""
    start = start.resolve()
    for d in [start, *start.parents]:
        if (d / MANIFEST).is_file():
            return d
    raise BerliozError(f"No {MANIFEST} found in {start} or any folder above it.")


def _page(entry: dict, where: str) -> Item:
    if "file" not in entry:
        raise BerliozError(f"{where} has no `file =` line.")
    return Item(kind="page", file=entry["file"], title=entry.get("title", ""),
                status=entry.get("status", ""), notes=entry.get("notes", ""))


def load_book(root: Path) -> Book:
    path = root / MANIFEST
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise BerliozError(f"{MANIFEST} has a mistake in it: {e}") from None

    items: list[Item] = []
    for n, entry in enumerate(data.get("item", []), start=1):
        kind = entry.get("kind", "page")
        where = f"Item {n} in {MANIFEST}"
        if kind == "page":
            items.append(_page(entry, where))
        elif kind == "contents":
            items.append(Item(kind="contents", title=entry.get("title", "Contents")))
        elif kind == "chapter":
            pages = [_page(p, f"A page in chapter “{entry.get('title', n)}”")
                     for p in entry.get("page", [])]
            items.append(Item(kind="chapter", title=entry.get("title", f"Chapter {n}"),
                              status=entry.get("status", ""), notes=entry.get("notes", ""),
                              pages=pages))
        else:
            raise BerliozError(f"{where} has kind = \"{kind}\"; use page, contents or chapter.")
    return Book(root=root, info=data.get("book", {}), items=items,
                checklist=data.get("checklist", []))


# --------------------------------------------------------------------------
# Music: compile each .ly file into one PDF (and PNG preview) per system
# --------------------------------------------------------------------------

# One output file per system, and a list of the systems that end with \pageBreak.
LILY_SETTINGS = Path(__file__).resolve().parent / "berlioz-music.ly"

LILY_FLAGS = [
    f"-dinclude-settings={LILY_SETTINGS}",
    "-dbackend=eps", "-daux-files",
    "-dinclude-eps-fonts", "-dgs-load-fonts",
    "-dseparate-page-formats=pdf,png", "-dresolution=150",
    "-dno-point-and-click",
]


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise BerliozError(f"`{name}` isn't installed, or isn't on your PATH.")
    return path


def _version(tool: str) -> str:
    out = subprocess.run([tool, "--version"], capture_output=True, text=True)
    return out.stdout.splitlines()[0] if out.stdout else ""


def music_sources(root: Path) -> list[Path]:
    src = root / MUSIC_SRC
    return sorted(src.rglob("*.ly")) if src.is_dir() else []


def _shared_includes(root: Path) -> list[Path]:
    """.ily files: a change to any of them recompiles all the music."""
    files: list[Path] = []
    for d in (root / STYLE_DIR, root / MUSIC_SRC):
        if d.is_dir():
            files.extend(sorted(d.rglob("*.ily")))
    return files


def _music_key(ly: Path, shared: list[Path], lily_version: str) -> str:
    h = hashlib.sha256()
    h.update(lily_version.encode())
    h.update(" ".join(LILY_FLAGS).encode())
    for f in [LILY_SETTINGS, ly, *shared]:
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()


@dataclass
class MusicResult:
    source: str           # path relative to the book folder
    compiled: bool        # False when it was already up to date
    ok: bool
    messages: list[str]   # errors and warnings, already tidied up


def _tidy_lily_log(log: str, root: Path) -> list[str]:
    """Keep only errors and warnings, with the source line that follows."""
    lines = log.splitlines()
    keep: list[str] = []
    for i, line in enumerate(lines):
        if re.search(r"\b(error|warning|fatal)\b", line, re.I) and "Success" not in line:
            keep.append(line.replace(str(root) + os.sep, ""))
            keep.extend(lines[i + 1:i + 3])  # LilyPond shows the code under it
    return keep


def _compile_one(lily: str, root: Path, ly: Path) -> MusicResult:
    rel = ly.relative_to(root)
    stem = rel.relative_to(MUSIC_SRC).with_suffix("")
    out_base = root / BUILD / MUSIC_SRC / stem
    out_base.parent.mkdir(parents=True, exist_ok=True)
    # Drop stale systems, but not those of a longer name such as "scale-2".
    stale = re.compile(re.escape(out_base.name) + r"-(\d+|systems)\.\w+")
    for old in out_base.parent.iterdir():
        if old.is_file() and stale.fullmatch(old.name):
            old.unlink()
    cmd = [lily, *LILY_FLAGS, "-I", str(root / STYLE_DIR), "-I", str(ly.parent),
           "-o", str(out_base), str(ly)]
    run = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    ok = run.returncode == 0 and (out_base.parent / (out_base.name + "-systems.count")).exists()
    msgs = _tidy_lily_log(run.stderr, root)
    if not ok and not msgs:
        msgs = run.stderr.strip().splitlines()[-5:]
    return MusicResult(str(rel), True, ok, msgs)


def compile_music(root: Path, force: bool = False, progress=None) -> list[MusicResult]:
    """Compile .ly files that changed since the last build (all if force)."""
    sources = music_sources(root)
    if not sources:
        return []
    lily = _tool("lilypond")
    version = _version(lily)
    shared = _shared_includes(root)
    cache_file = root / BUILD / MUSIC_SRC / "cache.json"
    cache = {}
    if cache_file.exists() and not force:
        try:
            cache = json.loads(cache_file.read_text())
        except json.JSONDecodeError:
            cache = {}

    results: list[MusicResult] = []
    todo: list[tuple[Path, str]] = []
    for ly in sources:
        rel = str(ly.relative_to(root))
        key = _music_key(ly, shared, version)
        if cache.get(rel) == key:
            results.append(MusicResult(rel, False, True, []))
        else:
            todo.append((ly, key))

    if todo and progress:
        progress(f"Engraving {len(todo)} music file{'s' if len(todo) != 1 else ''}…")
    workers = max(1, min(len(todo), (os.cpu_count() or 2)))
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(_compile_one, lily, root, ly): (ly, key) for ly, key in todo}
        for fut in concurrent.futures.as_completed(futures):
            ly, key = futures[fut]
            res = fut.result()
            results.append(res)
            if progress:
                progress(f"  {'✓' if res.ok else '✗'} {res.source}")
                for line in res.messages:
                    progress(f"      {line}")
            if res.ok:
                cache[res.source] = key
            else:
                cache.pop(res.source, None)

    # Forget files that no longer exist.
    live = {str(ly.relative_to(root)) for ly in sources}
    cache = {k: v for k, v in cache.items() if k in live}
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(cache, indent=1, sort_keys=True))
    results.sort(key=lambda r: r.source)
    return results


def engraved(root: Path, ly: Path) -> list[Path] | None:
    """What build/ holds for a music file, or None if it isn't up to date."""
    base = root / BUILD / MUSIC_SRC / ly.relative_to(root / MUSIC_SRC).with_suffix("")
    count = base.parent / (base.name + "-systems.count")
    breaks = count.with_suffix(".breaks")
    try:
        cache = json.loads((root / BUILD / MUSIC_SRC / "cache.json").read_text())
        key = _music_key(ly, _shared_includes(root), _version(_tool("lilypond")))
        if cache.get(str(ly.relative_to(root))) != key:
            return None
        systems = [base.parent / f"{base.name}-{i}.pdf"
                   for i in range(1, int(count.read_text().strip()) + 1)]
    except (OSError, ValueError):
        return None
    files = [count, breaks, *systems]
    return files if all(f.is_file() for f in files) else None


# --------------------------------------------------------------------------
# The Typst side: generate main.typ from the manifest, then compile it
# --------------------------------------------------------------------------

def _typst_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # JSON escapes are valid Typst escapes


def _tag(key: str) -> str:
    """Invisible marker that records which page an item starts on."""
    return (f"#context [#metadata((key: {_typst_str(key)}, page: here().page()))"
            f" <berlioz-item>]")


def chapter_key(title: str) -> str:
    return "chapter:" + title


def generate_main(book: Book) -> str:
    lines = [
        "// Generated by Berlioz from book.toml. Don't edit: your changes",
        "// would be overwritten. Change book.toml or style/style.typ instead.",
        '#import "/style/style.typ": *',
        "#show: book",
        "",
    ]
    main_started = False
    for it in book.items:
        if it.kind == "page":
            lines += [_tag(it.file), f'#include "/{it.file}"']
        elif it.kind == "contents":
            lines += [f"#contents-page(title: {_typst_str(it.title)})", _tag("contents")]
        elif it.kind == "chapter":
            if not main_started:
                # The set rule starts a new page, so the updates land on it.
                lines.append('#set page(numbering: "1")')
                lines.append("#start-main-matter()")
                main_started = True
            lines += [f"#chapter({_typst_str(it.title)})", _tag(chapter_key(it.title))]
            for p in it.pages:
                lines += [_tag(p.file), f'#include "/{p.file}"']
        lines.append("")
    return "\n".join(lines)


def generate_page(book: Book, page_file: str) -> str:
    """A main file with just one page of the book, for previews.

    There's no page number, because that depends on the pages before it.
    """
    lines = ['#import "/style/style.typ": *', "#show: book"]
    for it in book.items:
        files = [p.file for p in it.pages] if it.kind == "chapter" else []
        if page_file in files:
            lines += ['#set page(numbering: "1", footer: none)', "#start-main-matter()"]
            if files[0] == page_file:       # the chapter's title is on this page
                lines.append(f"#chapter({_typst_str(it.title)})")
            break
    else:
        lines.append("#set page(footer: none)")
    return "\n".join([*lines, f"#include {_typst_str('/' + page_file)}", ""])


@dataclass
class BuildResult:
    ok: bool
    pdf: Path | None
    music: list[MusicResult]
    typst_messages: list[str]


def check_book(book: Book) -> list[str]:
    """Problems that would stop the build or that are easy to forget."""
    problems = []
    for f in book.page_files():
        if not (book.root / f).is_file():
            problems.append(f"Missing page file: {f}")
    used = _music_used(book)
    for ly in music_sources(book.root):
        name = str(ly.relative_to(book.root / MUSIC_SRC).with_suffix(""))
        if name not in used:
            problems.append(f"Music not used on any page: {ly.relative_to(book.root)}")
    for name in sorted(used):
        if not (book.root / MUSIC_SRC / (name + ".ly")).is_file():
            problems.append(f"A page uses music that doesn't exist: {MUSIC_SRC}/{name}.ly")
    return problems


def _music_used(book: Book) -> set[str]:
    """Music names that page files ask for, as in #music("long-tones/ex1")."""
    used: set[str] = set()
    for f in book.page_files():
        for path in music_on_page(book.root, f):
            used.add(path[len(MUSIC_SRC) + 1:-3])
    return used


def build(root: Path, force_music: bool = False, progress=None) -> BuildResult:
    book = load_book(root)
    missing = [f for f in book.page_files() if not (root / f).is_file()]
    if missing:
        raise BerliozError("These page files in book.toml don't exist:\n  " + "\n  ".join(missing))

    lost = [n for n in sorted(_music_used(book))
            if not (root / MUSIC_SRC / (n + ".ly")).is_file()]
    if lost:
        raise BerliozError("Pages use music that doesn't exist:\n  "
                         + "\n  ".join(f"{MUSIC_SRC}/{n}.ly" for n in lost))

    music = compile_music(root, force=force_music, progress=progress)
    if any(not m.ok for m in music):
        return BuildResult(False, None, music, [])

    typst = _tool("typst")
    build_dir = root / BUILD
    build_dir.mkdir(exist_ok=True)
    main = build_dir / "main.typ"
    main.write_text(generate_main(book), encoding="utf-8")
    if progress:
        progress("Laying out the book…")
    pdf = book.pdf_path
    run = subprocess.run(
        [typst, "compile", "--root", str(root), str(main), str(pdf)],
        cwd=root, capture_output=True, text=True,
    )
    msgs = [l for l in run.stderr.splitlines() if l.strip()]
    ok = run.returncode == 0
    if ok:
        if progress:
            progress("Making page previews…")
        _make_previews(typst, root, main)
        stamp = build_dir / "last-build"
        stamp.write_text(_dt.datetime.now().isoformat(timespec="seconds"))
    return BuildResult(ok, pdf if ok else None, music, msgs)


PREVIEW_DIR = "pages"   # inside build/
PREVIEW_PPI = 72


def _make_previews(typst: str, root: Path, main: Path) -> None:
    """Render each page as a PNG and record which page each item starts on."""
    out = root / BUILD / PREVIEW_DIR
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.png"):
        old.unlink()
    subprocess.run([typst, "compile", "--root", str(root), str(main),
                    str(out / "{0p}.png"), "--ppi", str(PREVIEW_PPI)],
                   cwd=root, capture_output=True)
    # `typst eval` is the newer way; `typst query` works on older versions.
    query = "query(<berlioz-item>).map(it => it.value)"
    attempts = [[typst, "eval", query, "--in", str(main), "--root", str(root)],
                [typst, "query", "--root", str(root), str(main), "<berlioz-item>",
                 "--field", "value"]]
    page_map: dict[str, int] = {}
    for cmd in attempts:
        run = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
        if run.returncode == 0:
            try:
                for entry in json.loads(run.stdout):
                    page_map.setdefault(entry["key"], entry["page"])
                break
            except (json.JSONDecodeError, KeyError, TypeError):
                pass
    (root / BUILD / "pagemap.json").write_text(json.dumps(page_map, indent=1))


def preview_pages(root: Path) -> list[Path]:
    """The page images from the last build, in page order."""
    d = root / BUILD / PREVIEW_DIR
    if not d.is_dir():
        return []
    pngs = [p for p in d.glob("*.png") if p.stem.isdigit()]
    return sorted(pngs, key=lambda p: int(p.stem))


def page_map(root: Path) -> dict[str, int]:
    """Item key (page file, "contents" or "chapter:<title>") -> first page."""
    f = root / BUILD / "pagemap.json"
    try:
        return json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


# --------------------------------------------------------------------------
# Saving book.toml and making new pages and exercises
# --------------------------------------------------------------------------

MANIFEST_HEADER = """\
# The book's plan. Berlioz builds the pages in the order listed here.
# Move an [[item]] block (or a [[item.page]] inside a chapter) to reorder,
# or use the Berlioz app, which rewrites this file (comments here are kept,
# comments further down are not).
#
# status: idea, draft, written, proofed, done
# notes:  anything you want to remember about that part
"""


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return json.dumps(str(v), ensure_ascii=False)  # valid TOML basic string


def _toml_pairs(d: dict, indent: str = "") -> list[str]:
    return [f"{indent}{k} = {_toml_value(v)}" for k, v in d.items()
            if v not in ("", None) and not isinstance(v, (dict, list))]


def _page_dict(p: Item) -> dict:
    return {"file": p.file, "title": p.title, "status": p.status, "notes": p.notes}


def manifest_text(book: Book) -> str:
    out = [MANIFEST_HEADER, "[book]", *_toml_pairs(book.info), ""]
    for it in book.items:
        out.append("[[item]]")
        if it.kind == "page":
            out += _toml_pairs({"kind": "page", **_page_dict(it)})
        elif it.kind == "contents":
            out += _toml_pairs({"kind": "contents", "title": it.title})
        else:
            out += _toml_pairs({"kind": "chapter", "title": it.title,
                                "status": it.status, "notes": it.notes})
            for p in it.pages:
                out += ["", "  [[item.page]]", *_toml_pairs(_page_dict(p), "  ")]
        out.append("")
    if book.checklist:
        out.append("# Things to do before publishing.")
    for c in book.checklist:
        out += ["[[checklist]]", *_toml_pairs({"task": c.get("task", ""),
                                               "done": bool(c.get("done"))}), ""]
    return "\n".join(out)


def save_book(book: Book) -> None:
    """Write book.toml safely: to a temporary file first, then swap it in."""
    path = book.root / MANIFEST
    tmp = path.with_suffix(".toml.tmp")
    tmp.write_text(manifest_text(book), encoding="utf-8")
    tomllib.loads(tmp.read_text(encoding="utf-8"))  # never save a broken file
    os.replace(tmp, path)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "untitled"


def unique_path(path: Path) -> Path:
    n = 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
        n += 1
    return candidate


PAGE_TEMPLATES = {
    "Text page": '#import "/style/style.typ": *\n\n== {title}\n\nWrite here.\n',
    "Exercise page": ('#import "/style/style.typ": *\n\n== {title}\n\n'
                      'Instructions for the whole page.\n\n'
                      '// Add exercises with the app\'s "New exercise" button, or:\n'
                      '// #exercise("Title", "folder/name")[Instructions.]\n'),
    "Blank page": '#import "/style/style.typ": *\n\n',
}

MUSIC_TEMPLATE = """\
\\include "house.ily"

\\relative c'' {
  \\time 4/4
  c1 \\bar "|."
}
"""


def new_page_file(root: Path, folder: str, title: str, template: str) -> str:
    """Create a page file from a template. Returns its path within the book."""
    path = unique_path(root / "pages" / folder / (slugify(title) + ".typ"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PAGE_TEMPLATES[template].format(title=title), encoding="utf-8")
    return str(path.relative_to(root))


def new_exercise(root: Path, page_file: str, folder: str, title: str) -> str:
    """Create a .ly file and add an #exercise to the end of the page.

    Returns the new music file's path within the book.
    """
    ly = unique_path(root / MUSIC_SRC / folder / (slugify(title) + ".ly"))
    ly.parent.mkdir(parents=True, exist_ok=True)
    ly.write_text(MUSIC_TEMPLATE, encoding="utf-8")
    name = str(ly.relative_to(root / MUSIC_SRC).with_suffix(""))
    page = root / page_file
    text = page.read_text(encoding="utf-8").rstrip("\n")
    text += f"\n\n#exercise({_typst_str(title)}, {_typst_str(name)})[\n  Instructions.\n]\n"
    page.write_text(text, encoding="utf-8")
    return str(ly.relative_to(root))


def music_on_page(root: Path, page_file: str) -> list[str]:
    """Music files a page uses, as paths within the book."""
    p = root / page_file
    if not p.is_file():
        return []
    text = p.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^\s*//.*$", "", text)  # skip commented-out lines
    names = re.findall(r'#music\s*\(\s*"([^"]+)"', text)
    names += re.findall(r'#exercise\s*\(\s*(?:\[[^\]]*\]|"[^"]*")\s*,\s*"([^"]+)"', text)
    seen = dict.fromkeys(names)
    return [f"{MUSIC_SRC}/{n}.ly" for n in seen]


# --------------------------------------------------------------------------
# "Where was I?": status, notes and recent changes
# --------------------------------------------------------------------------

def last_build_time(root: Path) -> _dt.datetime | None:
    stamp = root / BUILD / "last-build"
    if stamp.exists():
        try:
            return _dt.datetime.fromisoformat(stamp.read_text().strip())
        except ValueError:
            return None
    return None


def changed_since_build(root: Path) -> list[str]:
    since = last_build_time(root)
    if since is None:
        return []
    t = since.timestamp()
    out = []
    for p in root.rglob("*"):
        if p.is_file() and BUILD not in p.relative_to(root).parts \
                and not p.name.startswith(".") and p.stat().st_mtime > t:
            out.append(str(p.relative_to(root)))
    return sorted(out)


def add_note(root: Path, text: str) -> None:
    notes = root / NOTES
    stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    if not notes.exists():
        notes.write_text("# Session notes\n\n", encoding="utf-8")
    with notes.open("a", encoding="utf-8") as f:
        f.write(f"- {stamp}: {text}\n")


def recent_notes(root: Path, n: int = 5) -> list[str]:
    notes = root / NOTES
    if not notes.exists():
        return []
    lines = [l[2:] for l in notes.read_text(encoding="utf-8").splitlines() if l.startswith("- ")]
    return lines[-n:]


def new_book(dest: Path, title: str | None = None) -> Path:
    if dest.exists() and any(dest.iterdir()):
        raise BerliozError(f"{dest} already exists and isn't empty.")
    shutil.copytree(TEMPLATE_DIR, dest, dirs_exist_ok=True)
    if title:
        manifest = dest / MANIFEST
        text = manifest.read_text(encoding="utf-8")
        text = re.sub(r'^title = ".*"$', f"title = {_typst_str(title)}", text, count=1, flags=re.M)
        manifest.write_text(text, encoding="utf-8")
    add_note(dest, "Book created from the Berlioz template.")
    return dest
