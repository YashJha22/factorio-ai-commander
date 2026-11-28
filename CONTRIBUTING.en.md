# Contributing Guide

[中文](CONTRIBUTING.md) · **English**

Thanks for your interest in Factorio AI Commander! Bug reports, new production templates, pathfinding fixes and typo
fixes are all welcome. Issues and pull requests can be written in English or Chinese.

By participating in this project you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.en.md).

## Contents

- [Ways to help](#ways-to-help)
- [Development setup](#development-setup)
- [Project layout and layering rules](#project-layout-and-layering-rules)
- [Working on the Lua mod](#working-on-the-lua-mod)
- [Tests](#tests)
- [In-game verification](#in-game-verification)
- [Commits and pull requests](#commits-and-pull-requests)
- [What not to commit](#what-not-to-commit)

## Ways to help

- **Report bugs**: open an issue with the [bug report form](https://github.com/saudademjj/factorio-ai-commander/issues/new/choose).
  Factorio problems depend heavily on the save, so please include the game version, whether Space Age is enabled,
  the mod version, the build mode and logs.
- **Suggest features**: new production lines, new planets, new ways to give orders — use the feature request form and
  describe what you want to do in game.
- **Contribute code**: check for a related issue first. For larger changes (a new subsystem, changing a tool's
  interface, changing the save format), please open an issue to discuss the direction before you start.
- **Improve docs**: mistakes, steps that don't work, translations — feel free to open a PR directly.

Not sure where to start? Look for issues labeled `good first issue` or `help wanted`.

## Development setup

Requirements:

- Python 3.11 or newer (CI runs 3.11 and 3.13)
- Factorio 2.1 — not needed for offline tests; needed for in-game verification (base game or Space Age)

```bash
git clone https://github.com/saudademjj/factorio-ai-commander.git
cd factorio-ai-commander
python -m venv .venv
.venv/bin/pip install -e ".[dev]"        # Windows: .venv\Scripts\pip install -e ".[dev]"
```

To connect to a running game, follow the [quick start in the README](README.en.md#quick-start-3-steps-in-60-seconds) and run
`fai setup` and `fai doctor`.

## Project layout and layering rules

The project has two parts:

| Part | Location | Role |
|---|---|---|
| Lua mod | `mod/factorio_ai_bridge/` | Runs inside the game: RCON interface, build queue, AI character, event queue |
| Python commander | `server/` | Runs outside the game: planning and scheduling, split into ten layers `L0`–`L9` |

The Python commander is a **strictly lower-triangular** ten-layer stack. Higher layers may depend on lower ones, never
the other way round:

```
L0 core → L1 rules → L2 perception → L3 world → L4 geometry → L5 planning
       → L6 logistics → L7 operations → L8 execution → L9 interface
```

These rules are enforced by tests (`tests/test_architecture_axioms.py`, `tests/test_axiomatic_layers.py`,
`tests/test_lua_axioms.py`); breaking them fails CI:

- Only import modules from the same layer or a lower one.
- `L4 geometry` is pure functions: no disk or network I/O, no dependency on `world`.
- World state is read and written only through `WorldStore` in `L3`; don't keep a second copy elsewhere.
- Each tool is registered once in the `ToolRegistry` in `L9`. Both the MCP server and `fai agent` are generated from
  it, so don't define a tool in two places.

The global safety constraints (C1–C6) are non-negotiable; see the
[architecture blueprint](docs/AXIOMATIC_DESIGN_BLUEPRINT.md) (in Chinese). The two you will meet most often:

- **C1 No damage**: the AI only builds on empty ground or over trees and rocks, keeps a safety margin from player
  buildings, never removes or modifies player entities, and stays out of areas marked `[NO_AI]`.
- **C3 No cheating by default**: commands go through the `/fai` channel, which keeps achievements enabled; `instant`
  build mode is only used when the player explicitly turns it on.

## Working on the Lua mod

The mod runs in Factorio's deterministic multiplayer simulation, so there are a few extra rules:

- **Use the 2.x API**: keep state in `storage` (not 1.1's `global`), use `helpers.*` for JSON and `prototypes.*`
  for prototypes.
- **Keep multiplayer deterministic**: don't use `math.random` (use `game.create_random_generator`) and don't use
  `game.player` (it is `nil` under RCON and on servers).
- **Use `defines.direction.*` for directions**: 2.x has 16 directions, so don't hard-code numbers or do arithmetic
  on directions.
- **Bump the version in `info.json` whenever you add a new `storage` field.** New fields are initialised in
  `init_storage` with `storage.x = storage.x or {}`, which only runs in `on_init` and `on_configuration_changed`.
  Without a version bump, existing saves never get the new field and will error.
- Set `factorio_version` in `info.json` to `"2.1"`, not a specific patch version.
- After changing the mod, run `fai pack-mod` to make sure it still packages.

The first three rules are checked statically by `tools/check_lua_api.py`, which also runs in CI. If you have the game
installed, you can run a fuller check against the game's own API docs:

```bash
.venv/bin/python tools/check_lua_api.py <game dir>/doc-html/runtime-api.json
```

## Tests

```bash
.venv/bin/python -m pytest -q
```

- The whole suite is offline and runs against a fake game state, so you don't need the game. A full run takes
  more than ten minutes; while developing, run just the relevant files, e.g. `pytest -q tests/test_supply.py`.
- Bug fixes should come with a test that reproduces the bug; new features should cover their main branches.
- If you change planning or layout, the related collision, material-flow and power tests
  (such as `tests/test_layout_collision.py`) must pass.
- CI runs on Python 3.11 and 3.13: the Lua forbidden-pattern check, the full test suite, and a check that the
  packaged mod zip matches the source.

## In-game verification

Offline tests catch most problems, but building, pathfinding and logistics ultimately have to be checked in the game.
If your change touches any of the following, please include in-game results in the PR:

- The AI character's building, pathfinding or item fetching
- Any change to the Lua mod
- Actual production rates (claims like "red science stable at 0.5/s")

Please state the game version, whether Space Age is enabled, the map seed or save, the build mode
(`ghost` / `character` / `instant`), the order you gave, and the outcome (what got built, the rate, any errors).
Screenshots, recordings or logs help a lot.

If you can't run the game, that's fine — just say "offline tests only" in the PR and a maintainer will help verify.

## Commits and pull requests

**Branches**: branch off `main` with a name that says what you're doing, e.g. `fix/lane-audit-empty-belt` or
`feat/gleba-farm-template`.

**Commit messages** follow the [Conventional Commits](https://www.conventionalcommits.org/) style, in English or
Chinese:

```
fix(planning): count lanes with no producing machine as zero supply
feat(mod): give the AI character a pistol and magazines on respawn
docs(readme): add Linux dedicated server instructions
```

Common types: `feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `chore`. Put the area in parentheses, such as
`mod`, `planning`, `logistics` or `agent`.

**Pull request checklist**:

1. One PR does one thing, so it is easy to review and revert.
2. Fill in the PR template: what changed, why, and how you verified it.
3. Note user-visible changes under `[Unreleased]` at the top of [CHANGELOG.md](CHANGELOG.md) (create the section if
   it isn't there).
4. Bumped the mod version if you changed the mod; updated the [Agent guide](docs/AGENT_GUIDE.md) if you changed tool
   parameters.
5. Wait for review once CI is green. Discuss review comments before changing things — disagreeing is fine.

Contributions are released under this repository's [MIT license](LICENSE).

## What not to commit

These are already in `.gitignore`, but please double-check before committing:

- `server/config.toml` (local config, may contain an LLM API key) and `*.pw` (RCON passwords)
- Runtime state: `server/base_state.json`, `server/plans.json`, `server/planets/`, etc.
- Videos, screen recordings and large saves (`videos/`, `recordings/`)
- Personal details such as local paths, LAN IPs and server addresses

If you accidentally commit a secret, revoke it immediately and tell the maintainers privately as described in the
[security policy](SECURITY.en.md).
