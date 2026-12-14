# <Library> — Style Guide

This project adopts the Generalized Style Guide v2.3.3. Project rules below
add to it. Overrides and bypasses of generalized rules are listed under
"Generalized guide overrides" and nowhere else.

## Project facts

- **Packages:** <package IDs this repo publishes>
- **Targets:** <for example net8.0;net10.0>
- **Feed:** <GitHub Packages / nuget.org; publishing flow>
- **AOT stance (ST-PERF-04):** <trim/AOT compatible: yes/no, IsAotCompatible>

## Project rules

- **Public API:** SemVer per package (ST-BUILD-05). Breaking changes only
  in a major version; deprecate first with `[Obsolete]` naming the
  replacement and removal version.
- **Dependencies:** <which house packages this library consumes; anything
  deliberately not consumed goes in the overrides section as BYPASS-LIB>
- **Compatibility:** <supported framework versions and how long old majors
  receive fixes>
- **Docs:** every public member carries XML docs (ST-FMT-10, error in
  this repo); README and CHANGELOG ship with every package.

## Working in adopted code

- Touchpoints on grandfathered code are additive-only. Reuse by
  duplication first; extracting shared code from grandfathered
  files needs explicit approval recorded here.
- Mirrored copies (for example a copied test project beside the
  original) carry a byte-parity assertion test, or they drift.
- Package versions live in `Directory.Packages.props` (central
  management). Inline `PackageReference` versions are migration
  debt: `zh adopt --migrate-cpm` centralizes them.

## Generalized guide overrides

<!-- No tags yet. Add OVERRIDE (DEFAULT rules), BYPASS (REQUIRED rules,
     with approver and review date) or BYPASS-LIB (one package) lines
     here. Validate with the bypass-tag validator before merging. -->

## Open decisions

| # | Question | Default until decided |
|---|---|---|
| 1 | <question> | <default> |
