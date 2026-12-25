// House style for the whole book. Every page file starts with:
//   #import "/style/style.typ": *
// Change something here and every page follows.

// ---- Settings you're most likely to change --------------------------------

#let body-font = "TeX Gyre Pagella"
#let heading-font = "TeX Gyre Pagella"
#let accent = rgb("#7a2e12")      // headings, exercise titles, cover
#let text-width = 160mm           // must match line-width in house.ily
#let paper = "a4"

// The book's details from book.toml, so they're written in one place only.
#let info = toml("/book.toml").book

// ---- The book as a whole ---------------------------------------------------

#let in-main = state("berlioz-in-main", false)

#let running-header() = context {
  let here-page = here().page()
  // No header on a page where a chapter starts.
  let starts = query(heading.where(level: 1)).filter(h => h.location().page() == here-page)
  if starts.len() > 0 or not in-main.get() { return }
  let before = query(heading.where(level: 1).before(here()))
  if before.len() > 0 {
    set text(size: 9pt, fill: luma(90))
    align(right, smallcaps(before.last().body))
    v(-6pt)
    line(length: 100%, stroke: 0.4pt + luma(170))
  }
}

#let page-number() = context {
  set text(size: 9pt)
  align(center, counter(page).display())
}

#let book(body) = {
  set document(title: info.title, author: info.at("author", default: ""))
  set page(
    paper: paper,
    margin: (x: (210mm - text-width) / 2, top: 24mm, bottom: 24mm),
    header: running-header(),
    footer: page-number(),
    numbering: "i",  // front pages; Berlioz switches to 1, 2, 3 at the first chapter
  )
  set text(font: body-font, size: 11pt, lang: "en")
  set par(justify: true, leading: 0.7em, spacing: 1.1em)

  show heading: set text(font: heading-font, fill: accent)
  show heading.where(level: 1): it => {
    set text(size: 24pt, weight: "regular")
    v(18mm)
    it
    v(8mm)
  }
  show heading.where(level: 2): set text(size: 14pt)
  show heading.where(level: 2): set block(above: 1.6em, below: 0.8em)
  body
}

// ---- Structure (Berlioz puts these in for you from book.toml) ---------------

#let start-main-matter() = {
  pagebreak(weak: true)
  in-main.update(true)
  counter(page).update(1)
}

#let chapter(title) = {
  pagebreak(weak: true)
  heading(level: 1, title)
}

#let contents-page(title: "Contents") = {
  pagebreak(weak: true)
  heading(level: 1, outlined: false, title)
  outline(title: none, depth: 2)
}

// ---- Things to use on your pages ------------------------------------------

// Music made with LilyPond, from music/<name>.ly. Each line of music is a
// separate image, so long pieces can carry on onto the next page. A \pageBreak
// in the music starts a new page.
#let music(name, gap: 3mm) = {
  let base = "/build/music/" + name
  let count = int(read(base + "-systems.count").trim())
  let breaks = read(base + "-systems.breaks").split()
  for i in range(1, count + 1) {
    block(above: gap, below: gap, breakable: false, image(base + "-" + str(i) + ".pdf"))
    if str(i) in breaks { pagebreak(weak: true) }
  }
}

// A numbered exercise: title, optional instructions, then the music.
//   #exercise("Long tone on G", "long-tones/ex1")[Play softly.]
#let exercise-counter = counter("exercise")
#let exercise(title, name, ..instructions) = {
  exercise-counter.step()
  block(sticky: true, above: 1.6em, below: 0.6em, text(weight: "bold", fill: accent)[
    #context exercise-counter.display(). #title
  ])
  for body in instructions.pos() {
    block(sticky: true, below: 0.6em, body)
  }
  music(name)
}

// A shaded box for tips, warnings or practice advice.
#let tip(title: "Tip", body) = block(
  width: 100%, inset: 10pt, radius: 3pt, fill: accent.lighten(92%),
  stroke: (left: 2.5pt + accent),
)[#text(weight: "bold", fill: accent, title) #h(0.4em) #body]

// The cover: a full page with no margins, header or page number.
#let cover() = page(margin: 0pt, header: none, footer: none, fill: accent)[
  #let img = info.at("cover-image", default: none)
  #if img != none {
    place(image("/" + img, width: 100%, height: 100%, fit: "cover"))
  }
  #set text(fill: white, hyphenate: false)
  #set par(justify: false)
  #place(left + horizon, dx: 25mm, dy: -30mm, block(width: 160mm)[
    #text(size: 40pt, font: heading-font, info.title)
    #if "subtitle" in info {
      v(4mm)
      text(size: 16pt, style: "italic", info.subtitle)
    }
  ])
  #place(left + bottom, dx: 25mm, dy: -25mm, text(size: 14pt, info.at("author", default: "")))
]
