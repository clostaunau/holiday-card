# No damaged cards: Phase 0 and Phase 1

Date: 2026-12-24. Baseline: `main` @ `96390a0`, 4071 passed / 88 skipped
(84 are PNG visual tests that need raqm), coverage 94.12% (macOS, py3.12).
Status: Phases 0 and 1 requested by the owner on 2026-12-24, with PyPI deferred.
No `.pattern-config.json`; PDLC template defaults apply (`docs/specs/`).

## Why

An AI expert review on 2026-12-24 found that the open README roadmap would add
little, while the shipped tool can print a damaged card and exit 0. These were
reproduced on the baseline:

- A six-paragraph `--inside-message-md` letter loses its signature on 16 of 21
  templates. Exit 0, no warning.
- `**bold**` in Cormorant / PlayfairDisplay is regular in the PDF, bold in PNG.
- `create christmas-family-photo --voice warm --seed 1` prints
  "Wishing you a warm and joyful Christ...".
- `--salutation 'Dear 李雷,'` prints boxes. Exit 0.
- `pipx install holiday-card`, the README's first command, fails: not on PyPI.
- The CI audit job reports 100 advisories in 3 locked packages.

## Decisions (2026-12-24)

"Owner" = stated by the owner. "Default" = chosen while planning, open to veto
in the PR that implements it.

| # | Decision | By |
|---|---|---|
| N1 | PyPI publishing is deferred. Docs give the git install command. | Owner |
| N2 | An unfilled photo slot **warns** on final output (exit 0). Refusing would reverse documented behaviour (#65). "Unfilled" means the bundled placeholder image is still in the slot, not "no `-i`". `preview` does not warn. | Default |
| N3 | Text is **fitted first, refused last**: keep the template's position if it fits, else start higher, else shrink to a readable minimum, else raise (exit 2, no file written). Replaces the "multi-panel spill" roadmap item. | Default |
| N4 | **Text that fits today does not move.** Existing IR snapshots and visual baselines must not change for it. | Default |
| N5 | The readable minimum for inside letters is 9 pt body. A template's larger `min_font_size` wins. The P.S. keeps its 85% ratio. | Default |
| N6 | `overflow_strategy: truncate` is an explicit template request and may still print an ellipsis. Every other strategy must not drop text. | Default |
| N7 | A character the resolved font lacks is refused (exit 2), naming the character and font, and saying emoji are unsupported. | Default |
| N8 | Font files are not edited (Playfair reserves its font name). Unique names are set when fonts are registered. | Default |
| N9 | `moo-a6` bleed becomes 2 mm per side: 109 x 152 mm, MOO's UK figure. MOO's US page says 4.21 x 5.98 in (107 x 152 mm). Both pages read 2026-12-24; trim is 105 x 148 mm on both. **The owner confirms this in the PR.** | Default, needs confirmation |
| N10 | Pull requests are opened, not merged. Dependabot's PRs are left alone. | Default |

### Refinements found while writing the issues (2026-12-24)

All are defaults, open to veto in the PR that implements them.

- **N4** means no IR snapshot or visual baseline changes. Text whose current
  position is itself the defect does move: text after a bold Cormorant or
  Playfair span (S3), all `moo-a6` art by about 0.06% in scale (S5), and
  centred, right-aligned or stray-space mixed-style lines (S7). Inside text that
  ends between 0.5 in and the panel edge moves up into its box (S8).
- **N4 over "clear of art"**: 17 one-line curated covers already touch a small
  corner star (9 on `christmas-geometric`, 8 on `christmas-photo-ornament`).
  They are complete and legible, so they stay where they are (S9).
- **N5** is measured on the native panel, so every target gets the same lines.
  9 pt prints at 9.5 pt on `moo-a6` with `fill` and 8.8 pt with `letterbox`.
  Text a template already sets below 9 pt, and that prints in full, is kept.
- **N7** also covers combining marks and control characters, which the backends
  cannot draw correctly even when the font has a glyph. Text is composed to NFC
  first. Invisible characters are removed, not refused, even when the font lacks
  them.
- **N9**: MOO's UK page also prints 107 x 152 mm in its product size tile. The US
  size needs separate horizontal and vertical bleed, so it is not a constant
  swap.
- **Default text box**: `None` means 0.5 in inside the panel edge, widened just
  enough to hold a line at the template's own `y` (S8).

## Shared contract

```python
# core/errors.py
class CardContentError(ValueError): ...            # user content cannot be printed as asked
class MissingGlyphError(CardContentError): ...
class TextOverflowError(CardContentError): ...

# core/text_measure.py, TextMeasurer Protocol
def missing_glyphs(self, text: str, font_id: str) -> tuple[str, ...]:
    """Distinct characters of text that font_id cannot draw, in order of appearance."""

# core/models.py, TextElement (inches from the panel bottom; None = default box, see above)
box_top: float | None = None
box_bottom: float | None = None
```

The CLI maps `CardContentError` to `ExitCode.USAGE` (2) for `create` and
`preview`. No output file is left behind.

## Slices

| Slice | Delivers | After |
|---|---|---|
| S1 | Green CI: lock refresh, dated exception for any unfixed advisory, canary reports every gate | - |
| S2 | True README, gallery and CLAUDE.md; working install command; one list of open work | S1 |
| S3 | Real bold in PDF | S1 |
| S4 | Warning for unfilled photo slots | S1 |
| S5 | `moo-a6` size from a dated source | S1 |
| S6 | Missing characters refused; introduces the error classes | S1 |
| S7 | Rich-text line layout: centred/right lines with mixed styles, no space before punctuation | S6 |
| S8 | Letters fit or are refused (Markdown, letter fields, plain inside message), clear of art and photos | S7 |
| S9 | Covers fit or are refused; every curated line fits every template of its occasion | S8 |

S2-S6 can be built at the same time. They share a few files (`README.md`,
`CLAUDE.md`, `cli/commands.py`, `core/compiler.py`) in different places, so
whichever merges later rebases. S6-S9 all edit the text path of
`core/compiler.py`, so they run in order.

## Rules for every slice

- Failing tests first, committed separately, then the implementation.
- Do not regenerate goldens or visual baselines, add skips, or lower the
  coverage floor. A baseline that moves stops the slice for human review.
- Do not edit `RELEASE_NOTES.md` or `docs/engineering-log.md`; return the text.
  One close-out PR adds all entries, which avoids conflicts between slices.
- "Clear of art" is asserted from geometry over all 21 templates, never from
  extracted PDF text. The one exemption is the 17 covers named under "N4 over
  'clear of art'".

## Not in scope

PyPI, new templates, template restyling, new AI features, envelopes, recipient
lists, two-sided sheets, a paid MOO order. Whether MOO can print the inside
panels is a question only MOO can answer.
