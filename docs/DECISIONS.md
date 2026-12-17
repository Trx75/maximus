# Decision records

The code cites decisions as `ADR-nnn` — in docstrings, test names and inline comments.

Those numbers are historical markers, not links: the journals they name were written on the
development machine and ran to several thousand lines, and they are not shipped here. What
ships is the reasoning a reader of this tree needs, and it lives where the rule lives. Every
`ADR-nnn` citation sits beside the sentence it settled — the code comment, the test docstring
and `docs/ARCHITECTURE.md` carry the *why*, usually with the measurement that forced it.

So treat a citation you cannot look up as a pointer to read in place: if a comment says
"ADR-042's ceiling", the paragraph around it is the record. Comments that name a
"ROADMAP row" or cite a one-off probe script from `scripts/` point the same way — at the
development record of the machine the product grew on, journals and measurement drivers
alike, kept out of this repository on purpose. Everything that runs here is what the
README and `docs/TESTING.md` describe.
