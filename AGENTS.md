# AGENTS.md

- Course steps are in `docs/steps/` (git-ignored). Never copy course text into committed files.
- `docs/specs/` is the frozen history of the course steps. The code and the tests are the source of truth; don't update the specs.
- Don't stage or commit unless the developer asked you to.
- Text the subscriber sees (replies, cards, refusals) is in Russian until the move to English. Mark every other Russian-dependent spot with `# I18N: <what changes>`.
- A `# POST-QA: <what changes>` marker names a planned change at the spot it applies to. Remove the marker when the change lands.
- After changing dependencies run `make install`.
