% House style for all the music in the book.
% Every .ly file in music/ starts with:  \include "house.ily"
\version "2.24.0"

#(set-global-staff-size 19)

\paper {
  % Must match `text-width` in style.typ, so music lines up with the text.
  line-width = 160\mm
  indent = 0\mm
  ragged-last = ##t
  % The same font as the book text.
  property-defaults.fonts.serif = "TeX Gyre Pagella"
}

\header { tagline = ##f }

\layout {
  \context {
    \Score
    % Bar numbers at the start of each line only (the default), smaller.
    \override BarNumber.font-size = #-1
  }
}
