# nodecanvas-cli

Read, search, lint and edit [NodeCanvas](https://nodecanvas.paradoxnotion.com/) graphs — Behaviour Trees,
FSMs and Dialogue Trees — in a Unity project from the command line, without opening Unity.

Built for coding agents (it ships as a Claude Code plugin) and just as usable by hand.

![nodecanvas-cli: show, refs, apply --dry-run, lint](https://raw.githubusercontent.com/Primeer/nodecanvas-cli/main/docs/demo/demo.gif)

NodeCanvas stores a graph as one long JSON string inside a Unity YAML asset. A 120-node behaviour tree
is ~85 KB of folded JSON with GUID-linked variables and index-linked nodes. `nodecanvas-cli` shows the same tree
in ~10 KB of readable text, answers "where is this used?", and applies edits as validated batches that
are written back exactly the way Unity writes them.

```
$ nodecanvas-cli show Bot_BT
Bot_BT  [BT, repeat]  Assets/Graphs/Bot_BT.asset  nodes=10
vars: Self:Bot(pub)  Target:Unit  Alert:bool  Cool time:float  Speed:float
#0 Selector
├─#1 ? @Self.IsDead
├─#2 Sequencer "Fight"
│ ├─#3 ? !$Alert
│ ├─#4 Cooldown [coolDownTime=$Cool time]
│ │ └─#5 @Self.Attack($Target)
│ └─#6 ProbabilitySelector
│   ├─(w=1.0) #7 @Self.MoveTo((1.0, 0, -2.5))
│   └─(w=3.0) #8 SubTree → Sub_BT {Self←$Self, Alert→$Alert}
└─[off] #9 $Speed *= 2.0 // double the speed
```

## Features

- **show** — compact tree (BT), state list with ordered transitions (FSM), or script (Dialogue Tree).
  Default values are shown with their real meaning, read from the project's own C# sources.
- **refs** — reverse lookup across all graphs: who calls `Bot.Attack`, which graphs use a
  subtree, a variable, or a task type. Graphs bind C# members by name and break silently on renames;
  this finds them.
- **lint** — missing task/variable types, dangling blackboard references, reflection bindings to members
  that no longer exist, missing subgraphs and stale variable mappings, too many children for a node
  type, unreachable nodes, graph assets whose `m_Name` differs from the file name.
- **apply** — atomic batches of edit operations: add / remove / move / wrap / unwrap / replace nodes, set
  fields, connect and disable, blackboard variables, subgraph mappings, FSM transitions, dialogue
  choices. Short value forms (`"$Var"`, enum names, `[x, y, z]`, `{"call": "Type.Method", ...}`) are
  converted using the C# field types. Batches that introduce lint errors are not saved.
- **dt export / import / lint** — dialogue lines (statements, choices, translations) to CSV/JSON for writers
  and translators and back, keyed by node UIDs, with conflict detection; checks for empty lines,
  dangling choices and jumps, unknown actors and missing translations.
- **why / paths / stats** — why control reaches a node (conditions along the path from the root, FSM
  transitions in, dialogue choices), the same for every call of a member or write of a variable, and
  graph statistics.
- **owners / blackboards** — which prefabs and scenes run a graph (GraphOwner components, exposed
  variable overrides, owner blackboards), which other assets point at it (a field of a ScriptableObject, say),
  graphs nothing refers to, and Blackboard / GlobalBlackboard /
  AssetBlackboard contents; lint checks global variables and owner overrides against them.
- **types / members** — discover task and node types with their fields, defaults and enum members, and the
  properties/methods reflection tasks can call.
- Works on graph assets (`.asset`) and graphs bound to a `GraphOwner` in prefabs and scenes.
- Byte-exact: unchanged graphs round-trip identically; edited graphs are re-serialized with Unity's
  YAML folding and FullSerializer's key order, so diffs stay minimal.
- **verify --unity** — after editing, let the open Unity Editor import, deserialize and validate the graphs
  (through the [Unity CLI](https://docs.unity.com/) 1.0+ and the project's `com.unity.pipeline` package; 1.0 is
  preferred, older packages are still driven through their `eval_file`) and report NodeCanvas errors, Missing types,
  dropped blackboard bindings and console messages. `--changed` includes graphs affected by C# edits.
- Pure Python ≥ 3.9, no dependencies, no Unity required (except for `verify --unity`, `layout --unity` and `calibrate --unity`); the optional MCP
  server needs `nodecanvas-cli[mcp]`.

## Install

```bash
pipx install nodecanvas-cli                                                     # once published to PyPI
uvx --from git+https://github.com/Primeer/nodecanvas-cli nodecanvas-cli --help  # straight from the repository
python -m nodecanvas_cli --help                                                 # from a checkout, with src/ on PYTHONPATH
```

### Claude Code plugin

The repository is also a Claude Code plugin marketplace containing the `nodecanvas-cli` plugin, which adds a
skill that teaches the agent when and how to use the CLI:

```
/plugin marketplace add Primeer/nodecanvas-cli
/plugin install nodecanvas-cli@nodecanvas-cli
```

The plugin also puts `nodecanvas-cli` on the agent's PATH (Claude Code 2.1.91+), so no separate install is needed:
its `bin/` launcher runs the CLI from the plugin's own sources with any Python 3.9+, always in step with the skill.
The launcher is a POSIX `sh` script — it works on macOS, Linux, WSL and in Git Bash on Windows; it can also be
symlinked into a directory on your PATH. Set `NODECANVAS_PYTHON` to pick the interpreter. Older Claude Code
versions and agents that load the skill on its own can call `skills/nodecanvas-cli/scripts/nodecanvas-cli`.

Install the CLI with pipx as well when you want it in your own terminal or as an MCP server, or when the launcher
does not fit (native Windows shells without `sh`): pipx creates a regular `nodecanvas-cli` executable, `.exe` on
Windows, and the agent uses it the same way — whichever comes first on PATH wins. Update it with
`pipx upgrade nodecanvas-cli` together with the plugin, so the skill and the CLI stay on the same version.

### MCP server (Cursor, Codex, Gemini and other agents)

```bash
pipx install "nodecanvas-cli[mcp]"            # Python 3.10+
nodecanvas-cli --project /path/to/UnityProject mcp
```

A stdio MCP server whose tools wrap the commands (`show`, `node`, `refs`, `lint`, `apply`, `refactor_*`,
`why`, `owners`, …) and return the same compact text. Tools that write files (`apply`, `refactor_*`,
`new_graph`, `extract`, `inline`, `copy`) default to `dry_run=true`; pass `dry_run=false` to save.
Example client config:

```json
{"mcpServers": {"nodecanvas-cli": {"command": "nodecanvas-cli", "args": ["--project", "/path/to/UnityProject", "mcp"]}}}
```

## Usage

Run inside a Unity project (any subdirectory) or pass `--project <root>`.

```bash
nodecanvas-cli list [--kind bt|fsm|dt]
nodecanvas-cli show <graph> [--node N] [--depth D] [--expand] [--expand-depth N] [--positions]
nodecanvas-cli vars <graph>
nodecanvas-cli node <graph> <id>... [--raw]         # spec form accepted by apply (or raw JSON)
nodecanvas-cli diff <graph> [--rev HEAD]            # compact view vs a git revision
nodecanvas-cli refs <Type.Member | GraphName | $Variable | TaskType>
nodecanvas-cli dt export [graph...] [--locales en,ru] [--format csv|json] [-o file] | dt import <file> | dt lint
nodecanvas-cli why <graph> <node> [--expand] [--siblings]  # conditions on the way from the root to a node
nodecanvas-cli paths [graph] --to <Type.Member | $Var> [--reads]
nodecanvas-cli stats [graph] [--json]
nodecanvas-cli scaffold action|condition|decorator|composite <Name> --dir Assets/... [--field "x:BBParameter<float>=1"]
nodecanvas-cli owners [<graph> | --all]            # GraphOwners in prefabs/scenes, parent graphs, other assets
nodecanvas-cli blackboards [--global]
nodecanvas-cli lint [graph... | --changed] [--min info|warning|error] [--json]
nodecanvas-cli types [query] [--role action|condition|bt|composite|decorator|fsm|dt]
nodecanvas-cli members <Type> [filter] [--all] [--json]  # properties and method overloads
nodecanvas-cli refactor rename-member|rename-type|retarget ... [--dry-run]
nodecanvas-cli refactor rename-member Type.Old=New [Type.Old(P1,P2)=New ...] [--file pairs.txt]
nodecanvas-cli new <path.asset> --kind bt|fsm|dt [--var "Name:type[=value][:pub]"]
nodecanvas-cli extract <graph> <node> <new.asset> | inline <graph> <node> | copy <src> <node> <dst> <parent>
nodecanvas-cli apply <graph> <ops.json | -> [--dry-run] [--force]
nodecanvas-cli verify --unity [graph... | --changed] [--resave]   # load the graphs in the open Unity Editor
nodecanvas-cli layout <graph> [--node N] [--unity] [--dry-run]    # tidy a Behaviour Tree by node size
nodecanvas-cli calibrate --unity [graph...] [--write]             # compare estimated node sizes with Unity
```

`<graph>` is a path, an asset name, a unique prefix, or `Prefab.prefab:GameObject` for bound graphs;
`--kind bt|fsm|dt` disambiguates equally close matches. An exact name with the wrong kind stops
the command. For several owners named `Guard` in one file, use the address printed by `list`,
such as `Scene.unity:Guard#1003`. With `show --expand`, `--expand-depth N` controls the number
of nested graph levels (default 3). `--depth D` controls the depth of the main behaviour tree.

NodeCanvas does not store node sizes, so layout estimates them from the displayed text. For measured
sizes, use `layout --unity` with an open Editor. It draws a temporary graph and restores the previous
subgraph and selection. Undrawn nodes keep their estimates. To measure a bound tree, pass its owner
address from `list`. For a scene, open it in the Editor and save any pending edits first.

Configure layout in `nodecanvas-cli.json` at the Unity project root.

```json
{"layout": {"grid": 20, "level_gap": 100, "sibling_gap": 60}, "scaffold": {"comments": false}}
```

Gaps are clear space between node edges. `"sizing": "fixed"` brings back the old behaviour: nodes count as points and the
gaps (200 and 300 by default) are distances between their top-left corners. `calibrate --unity --write` stores the
character width of your Editor's font as `layout.char_width`. Calibration measures standalone assets
by default. Pass graph addresses to select specific graphs, including bound graphs. A node-count
mismatch stops the whole calibration before writing.

### Editing example

```json
[
  {"op": "add", "parent": "3", "index": 0, "id": "w",
   "node": {"$type": "ActionNode", "_action": {"$type": "Wait", "waitTime": "$Delay"}}},
  {"op": "wrap", "node": "w", "with": {"$type": "Cooldown", "coolDownTime": 2}},
  {"op": "add", "parent": "3", "node": {"$type": "ConditionNode",
   "_condition": {"check": "Bot.DistanceTo", "args": ["$Target"], "agent": "$Owner", "compare": ">", "value": "$Range"}}},
  {"op": "var-add", "name": "Range", "type": "float", "value": 4},
  {"op": "remove", "node": "12", "recursive": true}
]
```

```bash
nodecanvas-cli apply Bot_BT ops.json --dry-run   # prints a before/after diff of the compact view
nodecanvas-cli apply Bot_BT ops.json
```

All operations and value forms: [skills/nodecanvas-cli/references/ops.md](skills/nodecanvas-cli/references/ops.md).

### Checking and saving edits

Run `lint --json` for a project-wide check. It reports unreadable graphs and components
(`unreadable-graph` and `unreadable-owner`), inaccessible files, directories and C# sources,
incomplete or duplicate variable identities (`invalid-variable`) and conflicting Unity metadata
(`duplicate-guid`).
Scans keep the readable results and identify skipped files on stderr. A project-wide
`refactor` refuses to save after an incomplete scan. Fix the files or use `--graph` for a targeted edit.

The CLI stages all files before installing changes. It rechecks the original bytes
before each replacement and creates new assets and their `.meta` files only if absent.
If a write fails, it attempts to restore previous files while protecting intervening edits.
Replacement is atomic per file. An interrupted process or power failure can leave a multi-file
edit incomplete. Keep the project under version control and inspect the diff after a failure.

FSM reachability includes `AnyState` and other independent entry nodes. A `stale-mapping`
diagnostic includes a `prune-mapping` operation for the missing variable ID. Check the proposed edit
with `apply --dry-run`. It refuses to remove a live mapping or use an invalid child blackboard.

If code assigns a graph at runtime, copy the exact owner address from `owners --all` into the
project configuration after checking the assignment. This changes `owner-missing-graph` to an
informational `runtime-graph` for that owner. Broken graph references still produce diagnostics.

```json
{"owners": {"assigned_at_runtime": ["Assets/Prefabs/Agent.prefab:Agent"]}}
```

`verify --unity` validates an isolated snapshot of each graph in the open Editor. Unity may
reorder its object references during import. Both verification and measurement reconstruct the file's
table by GUID and file ID, retaining null entries. An unmatched object stops the operation with
`unresolved-reference`. With `--changed`, verification includes callers affected by C# edits and
their direct parent graphs. Compilation errors stop
the check even if the Editor still has the old assemblies loaded. Open scenes before verifying
bound graphs. A closed scene is reported as `scene-not-open` and skipped.

Use `--resave` in Edit Mode to reserialize standalone assets. Validation errors, lost bindings,
unsaved Editor changes, unexpected counts, a different start node or a serialization mismatch
prevent saving. The CLI checks that the file is unchanged before writing and never replays a save
after a lost connection. In `--json` output, `ok` describes verification and `saved` reports an actual
write. An unchanged asset also returns `saved: false`.

## How it works

- **Container codec** — finds `_serializedGraph` (assets) or `_boundGraphSerialization` (GraphOwner
  components) and decodes Unity's single- or double-quoted YAML. Untouched fields retain their original
  escapes, line endings and folding.
- **FullSerializer JSON** — numbers keep their original text and keys their order; new objects are
  written in FullSerializer's field order. Semantics of omitted values follow FullSerializer: a missing
  field keeps its C# initializer, while a serialized parameter without `_value` holds `default(T)`.
- **Schema from sources** — NodeCanvas ships as source code, so nodecanvas-cli scans the project's C# files
  lazily for task/node fields, initializers, enums,
  display names, connection limits and the methods available to reflection tasks. Without NodeCanvas
  sources, reading and editing still work with reduced detail. New assets use the installed
  NodeCanvas 3.x serializer version when its source is available. Concrete action and condition
  lists keep their original representation when FullSerializer omits `$type`.
- **Project index** — repeated `refs` searches reuse parsed references for unchanged files. A file's
  modification time, metadata change time and size determine when to rebuild its entry. Rendered labels
  also depend on C# sources, referenced assets and owner blackboards. The cache lives under `$XDG_CACHE_HOME/nodecanvas-cli`
  (default `~/.cache/nodecanvas-cli`). Set `NODECANVAS_CLI_CACHE_DIR` to relocate it, or
  `NODECANVAS_CLI_NO_CACHE=1` to disable cache reads and writes.
- **Normalization** — after an edit, nodes are renumbered the way the NodeCanvas editor does
  (depth-first from the root), `$id`s are written only on referenced nodes, and BT children keep a
  left-to-right position order matching their execution order.

## Limitations

- NodeCanvas 3.x serialization only. Explicit FullSerializer node `$id` values must match their
  positions in the node list. A conflict makes the graph unreadable because connections use these IDs.
- Graphs serialized to an external JSON file (`_externalSerializationFile`) are not supported.
- C# scanning is heuristic (no compiler): unusual declarations may be missed; lint reports unresolved
  members as warnings when a type's base classes live outside the project sources.
- The `node` command may emit `{"raw": ...}` to preserve a non-graph object such as an audio clip.
  Object indices apply only to the original graph. Use `copy`, `extract` or `new --from` to transfer
  a subtree and rebind its references.
- Moving a subtree between files requires portable object references. File-local objects and ambiguous
  indices whose meaning would change are rejected. Keep the relevant C# declarations available so the
  tool can distinguish Unity references from integer fields.
- Close the graph in the NodeCanvas editor (or let Unity reimport) before editing it externally.

## Development

```bash
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check . && mypy src  # versions pinned in CI
python scripts/benchmark_refs.py                  # 500 synthetic graphs, cold and warm searches
python tests/fixtures/generate.py      # regenerate synthetic fixtures
UPDATE_SNAPSHOTS=1 pytest              # refresh show snapshots
python scripts/roundtrip_check.py <UnityProject>   # read-only, fails on any byte difference
python -m build && python scripts/check_dist.py    # start with an empty dist directory
```

Tests use synthetic graphs and small stubs of the NodeCanvas API in `tests/fixtures/project/Assets/Stubs`.
NodeCanvas is a commercial asset and is not included.

For an integration check, open a disposable copy of a project with NodeCanvas and the Pipeline package.
Run the following from the copy. Use graph names or owner addresses from `list`. Repeat after a script
reload to catch changes to the Editor's reference table. Inspect `status`, `issues` and `console`
for each graph and compare the working tree before and after the checks.

```bash
nodecanvas-cli list --json
nodecanvas-cli lint --json
nodecanvas-cli verify --unity Bot_BT Bot_FSM --json
nodecanvas-cli layout Bot_BT --unity --dry-run
nodecanvas-cli calibrate --unity
```

## License

MIT. NodeCanvas is a product of Paradox Notion; this project is not affiliated with it.
