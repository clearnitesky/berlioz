# Berlioz

Organise and build music books written in **Typst** (text and layout) and
**LilyPond** (music). You write both in Satie, the editor that comes with
it; Berlioz keeps the plan, engraves the music and makes the PDF.

## The app

`berlioz-app` (or Berlioz in your applications menu) opens the last book you used.

- **Left:** the book's outline with page thumbnails. Drag to reorder (or
  Alt+↑/↓); pages can go into chapters, chapters stay at the top level.
  Double-click a page to open it in Satie.
- **Middle:** title, status and notes for the selected page or chapter. For a
  page, *Files* lists its text and the music it uses: double-click one to open
  it in Satie. **New exercise…** makes a LilyPond file and adds it to the end
  of the page.
- **Right:** *Pages* (the last build, scrolled to the selected item),
  *Where was I?* (notes, changes since the last build, problems, what isn't
  done), *Checklist*, and *Build log*.
- **Build PDF** (Ctrl+B) runs in the background. Edit → Choose editor for other files
  sets what opens files such as `notes.md` (e.g. `code` or `kate`).

Every change is saved to `book.toml` at once. If you edit `book.toml` by hand
while the app is open, it reloads. The app rewrites that file, so comments
below the header aren't kept.

Needs PySide6 (Qt 6); on Debian it's the `python3-pyside6.*` packages.

## Satie: writing the music and the pages

`satie FILE` (or Satie in your applications menu) edits LilyPond and Typst
files with a preview beside them. Berlioz opens `.typ`, `.ly` and `.ily` files
in it.

- **Preview** (Ctrl+Return or F5) saves the file and rebuilds the preview: the
  sheet music, with the book's house style and line breaks, or the finished
  page with its music. Page numbers and running headers are left out, as they
  depend on the rest of the book.
- Errors and warnings are listed underneath; click one to go to its line.
- **Play mode** (F11) shows only the preview, full screen. Esc comes back.
- `house.ily` and `style.typ` are shown through the exercise or page you
  previewed last, so you can see what a style change does.

Previews don't touch the book's `build/` folder.

## Commands

```
berlioz new FOLDER [--title "My Book"]   start a book from the template
berlioz build [--open] [--force]         engrave changed music, then make the PDF
berlioz status                           where was I? outline, checklist, problems, notes
berlioz note "text"                      add a dated line to notes.md
```

Run them inside the book folder. Needs `lilypond` (2.24+) and `typst` (0.14+).

## A book folder

```
book.toml          the plan: page order, chapters, status, notes, checklist
notes.md           session notes (berlioz note "…")
style/style.typ    house style for text: fonts, margins, headings, helpers
style/house.ily    house style for music: staff size, line width, font
pages/             your Typst pages, one file per page or section
music/             your LilyPond files, one per example or exercise
images/            pictures
build/             everything Berlioz makes (safe to delete)
```

- **Reorder** by moving `[[item]]` blocks in `book.toml`. Chapters, page
  numbers and the contents page follow.
- **Music on a page:** `#music("long-tones/ex1")` uses `music/long-tones/ex1.ly`.
  `#exercise("Title", "long-tones/ex1")[instructions]` adds a numbered title
  and instructions. Each line of music is a separate image, so long exercises
  can carry on onto the next page.
- **Page breaks:** `\pageBreak` in the music starts a new page after that line.
  Between exercises, use `#pagebreak()` in the page's text. A book made before
  this worked needs the current `#music` from `template/style/style.typ`.
- **Tips:** `#tip[…]` or `#tip(title: "Breathing")[…]`.
- **Same look in a new book:** copy `style/` across.
- `text-width` in `style.typ` and `line-width` in `house.ily` must match.

## How it works

Berlioz compiles each `.ly` file with LilyPond, one PDF per line of music
(`build/music/`), and only recompiles files that changed. It then writes
`build/main.typ` from `book.toml` and runs `typst compile`.
