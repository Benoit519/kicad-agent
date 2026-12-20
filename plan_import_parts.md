# Plan: find / download / import footprints, 3D models and symbols

The agent must answer requests such as "find a footprint and a 3D model for the mcp23017, then add an
mcp23017 component with that footprint and model", and "add the footprint I imported and assign it to U1".

## Decisions

- Sources: KiCad stock libraries (local, tried first) and LCSC / EasyEDA (public, no account).
  SnapEDA, Ultra Librarian and SamacSys need an account and are out of scope.
- Files are written to project-local libraries: `Agent_Footprints.pretty`, `Agent_Footprints.3dshapes`,
  `Agent_Symbols.kicad_sym`, registered in the project's `fp-lib-table` and `sym-lib-table`.
- Manual import accepts `.kicad_mod`, `.step`/`.stp`/`.wrl`, `.zip` and `.kicad_sym`.
- The LLM has no tools. Web access is done by code; the model only sees a table of candidates with opaque ids
  (`c1`, `c2`...) and picks from it with new DSL commands. It never receives a URL or a path to use.
- Nothing is written to the project before the user validates; the simulation runs on a copy, and apply keeps the
  existing backup / rollback / undo.

## Phases

0. Facts to check on KiCad 11: library table format, location of the installed 3D models, `kicad-cli` export
   commands for footprints and symbols.
1. `part_libraries.py`: names of the project libraries, idempotent edit of `fp-lib-table` / `sym-lib-table`
   (`${KIPRJMOD}` URIs). `schematic_actions` resolves footprints and symbols from the project libraries too.
2. `part_store.py` (server-owned store named by SHA-256, content sniffing, safe ZIP expansion) and
   `part_parse.py` (summaries, KiCad load check).
3. `safe_fetch.py` (HTTPS only, host allowlist, redirects rechecked, no private addresses, size cap) and
   `part_sources.py` (`KicadStock`, `EasyEda`).
4. Workflow node `find_parts` before `plan`; new commands `import_footprint`, `attach_3d`, `import_symbol`;
   `Editor` handlers (text and binary files), `verify` checks (file loads, every symbol pin has a pad, model path).
5. API `POST /parts`, `GET /parts/{id}/preview`, `part_ids` in runs; web button to import files.
6. Tests (no network), real KiCad test, README.

## Out of scope

SnapEDA / Ultra Librarian / SamacSys download, a global user library, automatic 3D offset fitting, multi-unit symbols.

## Risks

- Licence of downloaded parts is unknown; the review shows the source and a warning.
- Downloaded 3D models often need an offset or rotation fix.
- EasyEDA endpoints are unofficial and may change.
