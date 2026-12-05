# Contributing

Pull requests are welcome. Changes to `main` go through a pull request, and `main` accepts a change only when both jobs of the `check` workflow pass: `attestation` and `check`. The maintainer's own pull requests merge automatically once they pass; others are merged by the maintainer.

A change to an answer-affecting file (the eval path's code, `code/examples/findyfixy/data/`, the baseline, the price table, the lock file, or the compose file) also needs a passing eval gate run and the `code/examples/findyfixy/evals/attestation.json` it writes, in the same commit. With the hooks installed (the `hooks` target in `code/Makefile`), the pre-commit hook does this on exactly the staged files and refuses the commit if the gate fails; without them, run `make eval-gate` on a clean tree and commit the attestation. Either way the run needs the local models.

## Before you open one

- Run `make check`. Run `make test` too when `code/` changed.
- Use synthetic data only. Do not add personal data, secrets or local paths.
- Add a dependency only if it has an OSI-approved license, and say so in the pull request.
- Keep the change small and say how you checked it.

## Writing the docs

Four kinds of document have a fixed shape. A new document of these kinds takes its shape; an earlier one keeps the shape it was written in until it is next rewritten (a decision record never is; see `docs/adr/README.md`). All documents use plain language: short sentences in the active voice, every term and abbreviation defined at first use, one name per thing, the most important fact first, and nothing said twice. A fact lives in one place, and other documents point to it.

**A decision record** (`docs/adr/`, one per phase) answers what was decided and why, so a reader can disagree with it.
1. The decision in one or two sentences, its status and who decided.
2. Background: only the context a reader lacks.
3. The proposed change, with an interface example or a diagram.
4. The guiding principles that settle the trade-off, stated before the options.
5. The blueprint searched, then why do it and why not, side by side: the alternatives, the debt it creates, and what it conflicts with.
6. What would make it wrong.
7. Done means: the baseline it is measured against, what happens when it fails, and the docs it updates.
8. The top risks, each with its mitigation.

**A research-log entry** (`docs/research-log.md`) answers one question with a measurement. A protocol entry comes first, committed before the run; the results entry follows it.
1. The question in one line, then the answer at once (in the results entry).
2. The protocol: the unit, the sample size, the method, and the decision rule.
3. A no-change baseline first, so a setup bias shows before the real comparison.
4. The analysis unit matches the unit that was varied (a storm, not a request).
5. Results sliced by the segments that matter (each kind, each path), with any skew from one source named.
6. One picture carries the main finding.
7. A failure or a surprise is logged like any other result. The entry recommends nothing: what to do goes in a decision record.

**A code map** (the "Build on it" section of `docs/design.md`) answers where each part is and how to change it.
1. What the code is, in one sentence.
2. Where each part lives: a short table of part, job, and file.
3. How to plug in or change a part, as numbered steps, one action each.
4. The rules the tests enforce, each with its test.
5. The failure modes, in plain words.

A code comment says why, not how, and changes with the code.

**A README** answers whether this is for you and how to start.
1. One sentence on what it is.
2. Who it is for, and who it is not for.
3. Prerequisites and install.
4. Usage, with an example that runs.
5. How it works: the mechanism in a few lines and one picture.
6. Failure modes and limits, in plain words.
7. Links to the design, the decisions, and the research log, then contributing and the license.

## License

Contributions are licensed under Apache-2.0, the same terms as the project. See `LICENSE`.
