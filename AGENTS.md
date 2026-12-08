# AGENTS.md

- Course steps are in `docs/steps/` (git-ignored). Never copy course text into committed files.
- `docs/architecture.md` and `docs/decisions.md` describe the system for agents. The code and the tests are the source of truth, and a change that makes these docs wrong updates them in the same commit.
- Don't stage or commit unless the developer asked you to.
- After changing dependencies run `make install`.
