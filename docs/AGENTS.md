# Documentation agent guide

[`README.md`](README.md) is the maintained documentation index. Documentation gives the
codebase's direction and its rules; the code is the reference for its details. Keep every
file to its job:

- `specs/` says what is true now and is normative: general principles and cross-module
  design that other modules, Harness adapters or Task authors must obey or know, each with
  its reason in a sentence or two. No implementation details, measurement tables,
  step-by-step procedures or lists of edge cases the code shows.
- A fact about one implementation does not belong in a spec, however important it is to
  that implementation. The spec states at most the general rule and links to the owner:
  - one Provider's platform behavior →
    `packages/orbit-run/src/orbit/run/providers/README.md`;
  - one Gateway dialect's routes, statuses and quirks →
    `packages/orbit-run/src/orbit/run/gateway/README.md`;
  - one Harness's or agent program's behavior → its adapter's `README.md`.
- `guides/` says what an operator or Task author has to do, with the commands they need,
  briefly. A guide does not restate a spec.
- A package, Provider or Harness README states current behavior in a few lines and what a
  user must know to use it. A Provider's `AGENTS.md` records each of its decisions as
  problem, background, solution and decision in a few sentences, with a number only where it
  justifies the decision.
- Adding a Provider, Harness or dialect normally changes a spec by a list entry or a link,
  not a section. Documentation longer than the change it describes is a smell.
- A design that is not implemented belongs in an issue or pull request, never in a
  repository file. Superseded decisions live in Git history.
- Keep one fact in one owner and link to it; do not repeat command sequences across the
  root README, package READMEs and guides.
- Use canonical terms from `specs/lexicon.md` and update code, spec and tests together when
  a contract changes.

Documentation commands must be executable against the current CLI and use placeholder
credentials only.
