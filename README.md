# KiCad Agent

Phase 0: read-only schematic inventory and rules checks from saved files. Tested on Windows with Python 3.12 and KiCad 11.0.0. No Python packages are required for the CLI commands below.

```powershell
python .\schematic_inventory.py --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' 'C:\path\to\project.kicad_sch'
python .\schematic_inventory.py --check erc --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' 'C:\path\to\project.kicad_sch'
python .\schematic_inventory.py --check drc --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' 'C:\path\to\project.kicad_pcb'
python -B -m unittest -v test_schematic_inventory test_editor_status
```

Use the root schematic for a hierarchical project. Omit `--cli` if `kicad-cli` is on `PATH`. The command prints JSON with components, nets, and their pin connections. It uses a temporary netlist and labels every inventory as `source: disk`; it does not save the schematic or see unsaved editor changes. The inventory is limited to what KiCad exports in the netlist, not a complete list of all schematic symbols or pins.

Add `--check-editor` (needs the optional SDK packages below) to include an `editor` status from KiCad IPC: `open` (unsaved changes may exist and are not included), `not_open_in_reachable_editor`, or `unknown` when IPC cannot be reached. The project manager (`kicad.exe`) did not answer IPC in testing, so `unknown` and `not_open_in_reachable_editor` do not prove the project is closed. IPC cannot tell whether a document is modified, and its serialized text differs from the saved file, so unsaved changes are never diffed.

ERC and DRC return the KiCad JSON report, even when it contains violations. Neither command saves the project or includes pending edits.

## First agent

```powershell
.\.venv\Scripts\python.exe .\kicad_agent.py --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' --dry-run 'C:\path\to\project.kicad_sch'
.\.venv\Scripts\python.exe .\kicad_agent.py --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' --question 'Check the power supply' 'C:\path\to\project.kicad_sch'
```

Reads the saved schematic with `kicad-cli`, sends only its component list (reference, value, footprint) and nets to Copilot with no tools, and prints a typed analysis with provenance (`source: disk`, unsaved changes excluded, editor status). `--dry-run` prints the exact prompt and sends nothing. `--with-erc` also runs ERC on the saved file and adds its violations to the prompt as authoritative data; the ERC reflects the disk state only. `ungrounded_references` lists any reference the model cited that is not in the inventory. Findings are model opinions to review, not verified results; no file is modified.

## LangGraph workflow

```powershell
.\.venv\Scripts\python.exe .\kicad_workflow.py --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' [--analyze] [--request 'add a 10k resistor R2 between C1 pin 1 and +3.3V'] 'C:\path\to\project.kicad_sch'
```

The graph runs `read` (inventory, ERC, editor status) -> `analyze` (optional Copilot review, only with `--analyze`) -> `plan` -> `simulate` -> `review` -> `apply` or `declined`. Without `--request`, `plan` proposes a `PWR_FLAG` for each net that ERC reports as not driven. With `--request`, Copilot turns your sentence into a list of commands from a closed catalog:

| Command | Effect |
| --- | --- |
| `add_component REF LIB:SYMBOL VALUE [LIB:FOOTPRINT]` | Place a new single-unit symbol; the symbol and footprint must exist in the installed KiCad libraries |
| `set_value REF VALUE`, `set_footprint REF LIB:FOOTPRINT` | Change a field of an existing component |
| `set_property REF NAME VALUE` | Set or add a custom field such as `MPN` (not Reference, Value, Footprint or `ki_` fields) |
| `rename OLD NEW` | Change a reference designator |
| `delete REF` | Remove a component and the labels, power symbols and no-connect markers sitting on its pins; wires stay and ERC reports their dangling ends |
| `connect REF.PIN REF.PIN [as NETNAME]` | Join two pins with net labels (or reuse the one named net they already have) |
| `connect REF.PIN net NETNAME` | Tie a pin to a net; power nets get a real power symbol, a new name creates a named net (KiCad calls it `/NETNAME`) |
| `disconnect REF.PIN` | Remove the labels or power symbols that attach a pin; wired pins are refused |
| `no_connect REF.PIN` | Mark an unconnected pin as intentionally unused |
| `pwr_flag NETNAME` | Add a `PWR_FLAG` to an existing power net |
| `move REF X Y`, `shift REF DX DY` | Put a part at X,Y millimetres (snapped to the 1.27 grid) or move it relative to where it is. The labels, power symbols, no-connect markers and junctions on its pins travel with it and wires attached to its pins are dragged along with a bend that keeps them horizontal and vertical. Refused when a pin touches another pin, a wire passes through a pin, the spot is taken, the new wires would touch something else or the part would leave the sheet |
| `rotate REF ANGLE` | Turn a part 90, 180 or 270 degrees counter-clockwise (`-90` turns clockwise), with everything attached to its pins, as for a move |
| `mirror REF x\|y` | Flip a part top to bottom (`x`) or left to right (`y`), as for a move. KiCad turns a symbol first and mirrors the result; this was probed on an asymmetric transistor in all 12 combinations |
| `connect REF.PIN REF.PIN wire` | Draw a wire (straight, or an L whose corner and legs touch nothing else) instead of using labels; refused when no clean route exists |
| `connect REF.PIN net NETNAME global` | Use a global label, so the net is shared by every sheet without sheet pins; later connects to that name use global labels too |
| `note "TEXT" [X Y]` | Add a text note (bottom left by default, stacking upwards) |
| `rename_net OLD NEW` | Rename the net labels of a net on the current sheet; power nets are refused |
| `set_flag REF dnp\|in_bom\|on_board\|exclude_from_sim yes\|no` | Do-not-populate, bill of materials, board and simulation flags |
| `add_sheet NAME FILE.kicad_sch [X Y]` | Draw a hierarchical sheet symbol and create the new empty page next to the project (the file must not exist yet) |
| `sheet_pin SHEET PIN input\|output\|bidirectional\|passive` | Add a pin to a sheet symbol (inputs and passives on its left, the others on its right, the symbol grows to hold them) and the matching hierarchical label inside the sheet |
| `in NAME`, `in /`, `in ..` | Work inside a child sheet, back on the top sheet, or on the parent. References are unique over the whole design, so a part is edited while its own sheet is selected |
| `connect SHEET/PIN REF.PIN`, `connect SHEET/PIN net NETNAME` | Connect a sheet pin from its parent sheet like a part pin; inside the sheet, connecting a pin to a net named like the sheet pin moves that pin's hierarchical label onto it |
| `undo` | Put the file back as it was before the most recent applied modification (see below); it must be the only command |

The model never writes the file. Code parses and validates each command (known references and pins, free references, existing libraries and footprints, no quotes or backslashes in text, at most 40 commands, no merging of two named nets, no drawing wires through other pins), and a rejected plan is sent back to the model once with the reasons. Valid plans are then run on a throwaway copy of the project folder, where KiCad itself rereads the result: added or renamed components must exist, every requested connection or disconnection must be seen in the netlist, `no_connect` must clear the ERC pin warning, and a plan that does not rewire anything (moves, turns, mirrors, notes, flags, sheets) must leave the connectivity of every remaining component unchanged, which is how an accidental short from a dragged wire is caught. The `review` node pauses with LangGraph `interrupt` and prints the actions, the changes, the ERC before and after (including new violations, such as an unconnected pin on a new resistor or a label used on a single pin), the analysis and the editor status. Nothing is written until you answer `oui` (or `o`, `yes`, `y`); any other answer, an empty answer or end of input declines. If KiCad may have the project open (IPC status other than `not_open_in_reachable_editor`), a second `oui` is required to accept that the editor could overwrite the edit.

On approval, `apply` re-checks that the file is unchanged since the proposal, writes a backup next to it, edits the file atomically and runs the same KiCad checks. A failed check restores the original automatically; for ERC-fix runs a rise in ERC violations also restores it, while for your own requests new violations are shown for review instead. An ambiguous or impossible request ends with a question and writes nothing. Limits: sheets can be added, filled and connected but not moved or deleted, a sheet file may not be used by several sheets, symbols with several units or derived symbols are not supported, and new components are placed in columns of six to the right of the existing drawing, joined with net labels unless you ask for wires, so tidy the layout in KiCad. Hierarchical designs are edited as a whole: every sheet file the plan changes gets its own backup next to it, a new page is removed again if the checks fail, and the proposal is bound to a hash of every file of the design. KiCad names a net that crosses a sheet pin after the parent sheet's label, which the checks account for. The command-line checkpointer is in memory, so the pause only lasts for the running process; the API below keeps it in SQLite.

## Starting the site

From the repository folder:

```powershell
.\.venv\Scripts\python.exe .\kicad_api.py --root 'C:\Users\benoi\Documents' --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe'
```

Then open <http://127.0.0.1:8765/>. `--root` is a folder the agent may edit (repeat it for several), `--cli` is the `kicad-cli` executable; `--port`, `--db` and `--model` are optional. Stop the server with Ctrl+C.

## HTTP API

```powershell
.\.venv\Scripts\python.exe .\kicad_api.py --root 'C:\Users\you\Documents' --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe'
```

A local FastAPI service (`--port 8765`, `--db kicad-agent.sqlite`) runs the same graph with a SQLite checkpointer, so a run that is waiting for your validation survives a restart of the server. It listens on `127.0.0.1` only and has no login: anyone who can reach that port on your machine can send requests, although nothing is written without a decision that carries the `proposal_id` of the displayed proposal. Unknown `Host` headers and any request whose `Origin` is not the server itself are refused (so a website open in your browser cannot drive it), there is no CORS and no interactive documentation. Schematics must be inside a `--root` folder, and the client cannot choose the `kicad-cli` executable or the model.

| Route | Purpose |
| --- | --- |
| `POST /runs` `{"schematic": "...", "request": "...", "analyze": false, "undo_run_id": ""}` | Start a run in the background (202, returns `run_id`); empty `request` proposes ERC fixes; `undo_run_id` proposes undoing that applied run |
| `GET /runs/{id}` | `status` is `running`, `awaiting_validation` (with `review`: actions, changes, ERC before and after, new violations, `editor_risk`, `proposal_id`, `undo`), `finished` (with `outcome`, and `undo` when it was applied: whether it can still be undone and why not), `failed` or `stalled` (cut off by a restart; start a new run) |
| `POST /runs/{id}/decision` `{"approved": true, "proposal_id": "...", "accept_editor_risk": false}` | Validate or decline (202); `approved` and `proposal_id` are required, a mismatched `proposal_id` or a run that is not waiting gives 409, and a single decision is accepted per run |
| `GET /runs` | The 50 most recent runs |
| `POST /images` (raw PNG, JPEG or WebP bytes, `Content-Type: image/...`) | Store a photo (201, returns `image_id`, its SHA-256); the type is checked from the bytes, at most 5 MB |
| `GET /images/{image_id}` | The stored photo (only a 64-character hash is accepted) |
| `POST /parts?name=...` (raw bytes of a `.kicad_mod`, `.kicad_sym`, `.step`/`.stp`, `.wrl` or a `.zip` of them) | Check the file with KiCad and store each footprint, symbol and 3D model it holds (201, `{"parts": [{part_id, kind, name, summary}]}`); the kind comes from the bytes, at most 20 MB |
| `GET /parts/{part_id}/preview` | KiCad's SVG drawing of a stored footprint |
| `GET /previews/{name}` | A before or after SVG of a proposal (only generated names `<16 hex>-before-N.svg` or `-after-N.svg`, N from 1 to 4) |

Nothing is written before a decision with `approved: true`. `accept_editor_risk` must be `true` unless KiCad IPC confirms no editor has the project open, because saving from an open editor would overwrite the edit. The database holds the schematic text and proposals of each run, never the Copilot token.

### Web interface

Open `http://127.0.0.1:8765/` while the server runs. The page (French, no framework, no external requests) lets you send a request, follow the list of runs, and review a proposal: planned changes, ERC before and after, new violations, editor status and the optional Copilot analysis. A before/after preview of every sheet or board the proposal changes is drawn by `kicad-cli` (`sch export svg`, `pcb export svg`) from the simulated copy, cropped to what is drawn, and opens full size when clicked (at most four pages, 8 MB each; the export date inside the SVG is ignored when deciding which pages changed). **Appliquer au fichier** stays disabled while KiCad may have the project open until you tick the risk box, and **Refuser** writes nothing. Everything shown, including model output and schematic text, is inserted with `textContent`, and a strict Content-Security-Policy (no inline script or style, no eval, no framing) is sent on every response; tests fail if the page or script gains inline code, `innerHTML` or external URLs. The files are in `web/`.

### Memory and undo

The API keeps a compact record of every finished exchange in the SQLite file: the request, the commands, the outcome, the question the model asked, and the SHA-256 of the file before and after each applied edit. The six most recent exchanges about the same schematic are sent to Copilot as context (marked as context, never as instructions), so "connect it to the resistor you just added" or an answer to a question it asked is understood. Memory is per schematic, is lost if you delete the database file, and is not available to the command-line workflow.

Every applied edit writes a backup `<file>.agent-backup-<timestamp>` next to the schematic. An undo restores that backup, with the same review and validation as any other change (button **Annuler cette modification** on an applied run, or a sentence such as "annule ta dernière modification", or `POST /runs` with `undo_run_id`). It is refused unless all of these hold, so that it can never discard work:

- the schematic is byte for byte what the agent wrote (any edit made in KiCad or by hand since blocks it);
- the backup still exists and matches its recorded hash;
- it is the most recent applied modification that was not already undone, so repeating an undo walks back one step at a time.

The undo is simulated on a copy, shows its ERC result, needs the same editor-risk acknowledgement, keeps a safety copy of the file it replaces (so an undo can itself be reverted by hand), and restores the original if KiCad cannot read the restored file.

### Photo of a schematic

In the web page, pick a PNG, JPEG or WebP photo or screenshot of a circuit (5 MB at most). **Analyser la photo seulement** describes it and writes nothing; **Préparer la proposition** plans its reproduction in the chosen schematic, which you then review and validate like any other change. The API equivalent is `POST /images`, then `POST /runs` with `image_id` (and `image_only: true` to only describe it).

1. **Reading.** One Copilot call receives the image (as an inline attachment, with tools disabled) and returns a flat list of parts (`R1|resistor|10k`) and connections (`R1.2 C1.1`, `D1.K net GND`) plus its doubts. Code drops any entry that does not match the format or cites an unknown part, and reports what it dropped. Text inside the image is treated as data, never as instructions.
2. **Planning.** The reading goes to the planner with the pin numbers and names of the usual `Device:` symbols and of library symbols that match the printed type numbers (searched in the real KiCad libraries, single-unit and non-derived symbols only), so symbol names and pins are never invented. The plan is then simulated on a copy and reviewed exactly as before, with the reading shown next to the proposal. A photo plan may be retried three times and may contain up to 40 commands.
3. **Memory.** A photo is read once; asking to analyze it and then to reproduce it reuses the stored reading (tick **Relire la photo** to read it again). Corrections typed in the request win over the reading.

Photos are kept under their SHA-256 in `<database>-images/` next to the database (never named by the client) and are sent to Copilot only when a run uses them. The reading can be wrong: read the table and the doubts before validating. Limits: parts with several units (most op-amps, logic gates), derived symbols, sub-sheets and wire drawing are not supported, so such parts end with a question; reproduced circuits are laid out in columns joined by net labels, not drawn like the photo; rails such as GND and +5V become net labels unless the schematic already has the matching power symbol.

## Footprints, 3D models and symbols

Ask for a part in plain words ("trouve une empreinte et un modèle 3D pour le MCP23017, puis ajoute le composant avec") or import your own files with **Fichiers à importer** (`.kicad_mod`, `.step`/`.stp`/`.wrl`, `.kicad_sym` or a `.zip` of them) and say what to do with them ("ajoute l'empreinte importée et affecte-la à U1"). The design is in [plan_import_parts.md](plan_import_parts.md).

1. **Search, by code.** Copilot has no tools and no web access. When a request asks to find, search or download a footprint, model or symbol, one small call extracts the part numbers; code then searches the installed KiCad libraries (symbols by name, footprints through the symbol's `ki_fp_filters` and default footprint, with pad counts and whether a 3D model is attached) and, when nothing fits or a download is requested, EasyEDA / LCSC. Downloads go through a fetcher that allows only HTTPS on `easyeda.com` and `modules.easyeda.com`, refuses redirects and non-public addresses, and caps the size. The planner only sees a table of candidates with short refs (`p1`, `p2`...) and the commands `import_footprint p1 [as NAME]` (with its 3D model when it has one), `attach_3d p2 [Agent_Footprints:NAME]` and `import_symbol p3 [as NAME]`; it never handles a URL or a path.
2. **Where files go.** Into project libraries `Agent_Footprints.pretty` (3D models in `Agent_Footprints.3dshapes`) and `Agent_Symbols.kicad_sym`, registered in the project's `fp-lib-table` and `sym-lib-table` (created when missing). Foreign model paths inside an imported footprint are dropped. Later requests are told which names the project libraries already hold.
3. **Checks.** Every imported footprint and symbol must load in KiCad (`kicad-cli fp export svg` / `sym export svg`) at upload and again after writing, and each placed component must have a pad for every symbol pin. Otherwise the whole plan is rolled back. The review shows the source, the attribution text and KiCad's drawing of each imported footprint; the usual backup and undo cover the new files (undo deletes them and restores the tables).
4. **Uploads.** Files are stored under their SHA-256 in `<database>-parts/`; archives are expanded safely (bare file names only, entry and size limits).

Limits: only the schematic workflow imports parts (a board can then use `Agent_Footprints:NAME` with `change_footprint`); EasyEDA footprints are converted from their public JSON (pads, silkscreen lines, circles and arcs, holes, an automatic courtyard; polygon pads become rectangles) and their 3D placement is taken from their model data, so check the 3D viewer; symbols come from KiCad libraries or your files, not from EasyEDA; SnapEDA, Ultra Librarian and SamacSys need an account and are not downloaded. Licence: EasyEDA's library data requires the source notice "JLCEDA/EasyEDA Official Library" (the agent writes it into the footprint description and shows it in the review) and states commercial use as permitted when used in EasyEDA, so check the terms for your own use.

## Editing the PCB

Give the server or the web page a `.kicad_pcb` file instead of a schematic and the same pipeline edits the board: Copilot chooses commands from a closed catalog, code checks them, KiCad checks the result on a copy, you validate, and only then the file is written (backup first, atomic replace, undo). KiCad 11 has no Python board API, so the board text is edited directly and `kicad-cli` is the judge: `pcb drc` (with `--schematic-parity` when `<name>.kicad_sch` sits next to the board, and zones refilled in memory), `pcb export pos` to read back where KiCad puts each footprint, and `sch export netlist` for parts and nets. An empty request runs `sync`.

| Command | Effect |
| --- | --- |
| `sync` | Add the footprints the saved schematic assigns and the board lacks (in a grid beside the board) and set the net, pin function and link of every pad, exactly as KiCad names them (`/SIG`, `/sheet/NET`, `{slash}`); nothing is moved or deleted, parts without a footprint are reported |
| `add_footprint REF LIB:FP X Y [ROT] [front\|back] [VALUE]` | Add a footprint from the KiCad libraries (or the project `fp-lib-table`); linked to the schematic symbol of the same reference when there is one, otherwise a free part (mounting hole, test point) |
| `place REF X Y [ROT] [front\|back]`, `shift REF DX DY`, `rotate REF ANGLE`, `flip REF` | Move, turn and flip to the other side (mirrored top to bottom, KiCad's default); pads and texts keep their absolute angle in step |
| `lock REF`, `unlock REF`, `delete_footprint REF`, `change_footprint REF LIB:FP` | Locked parts are never moved; a swap keeps place, side and the nets of pads with the same number |
| `outline X Y W H [RADIUS]` | Board outline on `Edge.Cuts`, optionally with rounded corners; replaces the previous one |
| `route A B [LAYER] [WIDTH]` | Track between two points (`REF.PAD` or `X,Y`) on one layer; tries a straight line, then 45 degree corners, and refuses when every path would come closer than the clearance to another net |
| `track NET LAYER WIDTH P1 P2 ...` | Track along your own points; every segment must be horizontal, vertical or at 45 degrees and keep the clearance |
| `via NET X Y [DIAMETER DRILL]`, `ripup NET [LAYER]`, `track_width NET WIDTH` | Vias, tear up a net's copper, change track widths |
| `zone NET LAYER [X Y W H]`, `fill_zones` | Copper zone (the outline by default) filled by KiCad itself with `--refill-zones --save-board` |
| `text "TEXT" X Y [LAYER] [SIZE]` | Silkscreen text |
| `undo` | Restore the board as it was before the last applied modification (same safeguards as for schematics) |

What KiCad proves before you see the proposal: every footprint is where it was asked to be (position, orientation and side read back with `pcb export pos`), a track that should join two pads leaves them connected, no short circuit or track crossing appears that was not there before, and the DRC counts before and after are shown with every new finding (unrouted connections are shown in the table but not as warnings). A plan that fails any of these is rolled back or sent back to the model with the reason, up to three attempts. The review page shows the board before and after as SVG previews (copper and silkscreen). Footprints that move leave their tracks behind (the DRC then reports the dangling ends); rip up and route the net again.

Limits: no autorouter, no differential pairs or net classes, no inner-layer or blind via logic (a via joins the outer layers), no editing of the schematic from here (a footprint assigned only in the board is flagged by the parity check), 3D model offsets are not adjusted when a footprint is flipped, and `sync` does not delete footprints that left the schematic. KiCad descriptions in the DRC table follow your KiCad language.

## Fixing the schematic without the workflow

```powershell
.\.venv\Scripts\python.exe .\schematic_fix.py --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' 'C:\path\to\project.kicad_sch'
.\.venv\Scripts\python.exe .\schematic_fix.py --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' --approve TOKEN 'C:\path\to\project.kicad_sch'
.\.venv\Scripts\python.exe .\schematic_fix.py --cli 'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe' --copy-to 'C:\path\to\project_agent_copy' 'C:\path\to\project.kicad_sch'
```

The first command only prints a proposal and an `approval_token`. Nothing is written until you review it and rerun with `--approve TOKEN`, which edits the original file:

- The token binds the exact file content and proposal; if either changed, the edit is refused.
- A backup `<file>.agent-backup-<timestamp>` is written next to the file first, and the file is replaced atomically.
- ERC runs again on the result. If it fails or reports more violations than before, the original is restored automatically.
- The edit is refused unless IPC confirms no reachable editor has the project open. Saving from an editor that holds the old version would overwrite the edit, and an editor that cannot be reached shows as `unknown`. Close KiCad, or pass `--allow-open-editor` once you have checked yourself, then reopen the file in KiCad.

`--copy-to` instead applies the proposal to a new copy of the project folder and never writes the original. The only fix supported is adding one `PWR_FLAG` per power net for ERC `power_pin_not_driven`; it is derived from the ERC report, not from model output, and one flag per net avoids a power-output conflict. A flag asserts that the net is powered from outside this sheet, so confirm that is true. Flag placement may overlap the power symbol, so check it in KiCad.

## Optional SDK probes

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-probes.txt
.\.venv\Scripts\python.exe .\ipc_probe.py
.\.venv\Scripts\python.exe .\copilot_probe.py
```

- **IPC:** in KiCad, enable **Preferences > Preferences > Plugins > Enable KiCad API**. Open a demo in a standalone editor (`eeschema.exe` or `pcbnew.exe`) if the project manager does not respond. Use `--socket` to override the endpoint. The probe counts schematic symbol objects returned by IPC across all sheets (the sheet path is cleared, otherwise the editor returns only the root sheet), not components exported in a netlist. With the pinned `kicad-python` 0.9.3 (latest on PyPI), schematic symbols can only be counted: the package lacks the `SchematicSymbolInstance` message and `kipy.schematic` fails to import, so references, values and the netlist cannot be decoded. Reading them needs bindings generated from the KiCad 11 `.proto` files. Verified on KiCad 11.0.0: a label added in memory to a standalone `eeschema.exe` copy was visible through IPC before any save, and the schematic files stayed unchanged. A headless IPC test does not verify unsaved GUI changes. Closing a modified test editor prompts to save; terminate the test process instead of answering the prompt.
- **Copilot:** replace `token` in the local, Git-ignored `.env` with a GitHub token authorized for Copilot. The probe sends only a fictional component list, with no tools or project files, and expects a typed result with `component_count` equal to `2`. An optional `--model` selects the Copilot model. Validate this before wiring LangGraph.