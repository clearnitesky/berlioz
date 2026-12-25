%% LilyPond settings for all of Berlioz's music. Not part of any book.
\version "2.24.0"

% One output file per system (line of music).
\include "lilypond-book-preamble.ly"

% That mode has no pages, so LilyPond would drop \pageBreak. Write the numbers
% of the systems that end with one to NAME-systems.breaks, next to the
% NAME-systems.count that LilyPond writes. #music in style.typ reads both.
#(let* ((lily (resolve-module '(lily)))
        (get-stencils (module-ref lily 'generate-system-stencils))
        (write-aux (module-ref lily 'write-lilypond-book-aux-files))
        (breaks '()))
   (module-set! lily 'generate-system-stencils
     (lambda (paper-book)
       (set! breaks
             (let loop ((systems (ly:paper-book-systems paper-book)) (n 1))
               (cond ((null? systems) '())
                     ((eq? 'force (ly:prob-property (car systems)
                                                    'page-break-permission #f))
                      (cons n (loop (cdr systems) (1+ n))))
                     (else (loop (cdr systems) (1+ n))))))
       (get-stencils paper-book)))
   (module-set! lily 'write-lilypond-book-aux-files
     (lambda (basename count)
       (call-with-output-file (string-append basename "-systems.breaks")
         (lambda (port)
           (for-each (lambda (n) (format port "~a\n" n)) breaks)))
       (write-aux basename count))))
