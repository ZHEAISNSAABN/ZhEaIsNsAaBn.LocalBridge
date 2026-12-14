# <Project> — Style Guide

This project adopts the Generalized Style Guide v2.3.3. Project rules below
add to it. Overrides and bypasses of generalized rules are listed under
"Generalized guide overrides" and nowhere else.

## Project facts

- **Packages:** <package names this repo publishes, or "none - application">
- **Python:** <supported versions, e.g. 3.11+; where declared>
- **Layout:** <src layout or flat; entry points>
- **Feed:** <PyPI / private index; publishing flow>

## Project rules

- **Public API:** SemVer per package; `__init__.py` re-exports are the
  public surface, removals are breaking.
- **Dependencies:** <runtime dependencies and why each earns its place;
  anything deliberately not consumed goes in overrides as BYPASS-LIB>
- **Typing:** annotations on public functions; external dicts/JSON are
  parsed into typed objects at the boundary, never passed raw.
- **Errors:** <exceptions or result values for expected failures; the
  boundary where each is converted>
- **Tests:** unittest style, `assertEqual(actual, expected)`; a bug fix
  ships with a regression test that fails before the fix.
- **Docs:** README and CHANGELOG ship with every package release.

## Generalized guide overrides

<!-- OVERRIDE ST-XXX-00 reason="..." -->
