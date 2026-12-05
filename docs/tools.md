# Tools

Scripts that check the repository. Run them through `make check`, which supplies the packages they need.

- `tools/check_docs.py`: fails when a README names a file or make target that does not exist.
- `tools/scan_private.py`: blocks PII and secrets in commits, pushes and the working tree. The hooks in `.githooks/` call it. One exception, the owner's choice: the README's credit line may name the author (`owner_allowed`); the same name anywhere else still fails.
- `tools/diagram.py`: draws each decision diagram from its spec in `docs/adr/fig/`, and each design picture, such as the stack, from its spec in `docs/fig/`, with the live page's icons. Edit the spec, never the picture.
- `tools/adr_snapshot.py`: draws the architecture at the close of Parts 1 to 6 from `code/examples/findyfixy/src/findyfixy/console/static/architecture.html`, for the ADRs (`make adr-snapshot`). Those pictures are frozen and checked by hash, and the page stays at Part 6; later pictures come from specs drawn by `tools/diagram.py`.
- `tools/test_check_docs.py`, `tools/test_scan_private.py`, `tools/test_adr_snapshot.py` and `tools/test_diagram.py`: tests for the docs checker, the privacy scanner and the snapshot generator, and that every picture equals a fresh render of its spec. The stack picture's tests also check each version against the pin it names and each row's records against its tools.
