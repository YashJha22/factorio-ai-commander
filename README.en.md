# Factorio AI Commander

[简体中文](README.md) · **English**

**An AI engineer teammate in *Factorio* that plans your factory and builds it with its own hands.**

[![CI](https://img.shields.io/github/actions/workflow/status/saudademjj/factorio-ai-commander/ci.yml?branch=main&style=flat-square&label=CI&logo=githubactions&logoColor=fff&labelColor=0F172A)](https://github.com/saudademjj/factorio-ai-commander/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-1E52B8?style=flat-square&labelColor=0F172A)](LICENSE)
[![Factorio 2.1](https://img.shields.io/badge/Factorio-2.1%20%2B%20Space%20Age-E39827?style=flat-square&labelColor=0F172A)](https://factorio.com)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=fff&labelColor=0F172A)](https://www.python.org)
[![MCP](https://img.shields.io/badge/MCP-server-6E56CF?style=flat-square&logo=modelcontextprotocol&logoColor=fff&labelColor=0F172A)](https://modelcontextprotocol.io)

[Overview](#overview) · [Quick start](#quick-start-3-steps-in-60-seconds) · [User guide](docs/en/USER_GUIDE.md) · [Contributing](CONTRIBUTING.en.md)

<p align="center"><img src="docs/media/promo-preview.gif" alt="Promo preview: one @ai and your teammate is on it" width="720" /></p>

## Overview

Factorio AI Commander is an AI teammate for *Factorio 2.1*, supporting both the base game and Space Age. It has two
parts: a Lua mod inside the game and a Python commander outside it, talking to each other over RCON.

You just say what you want — for example, type `@ai build 0.5/s green science` in game chat — and the AI will:

1. **Read the situation**: the map, resources, power grid, existing production lines and research progress;
2. **Make a plan**: work out ratios, pick a site, lay out the main bus and lanes, add any missing smelting, mining
   and power, and queue research for anything not unlocked yet;
3. **Build it by hand**: walk over with its own character, mine, fetch items from its mall and place every entity —
   no cheating and achievements stay enabled by default;
4. **Keep it running**: report progress and shortages, move to a new ore patch when one runs dry, and resupply
   ammo and rebuild after attacks.

Highlights:

- **Two ways to give orders**: talk to it in game chat with `@ai` (`fai agent`, works with OpenAI, DeepSeek,
  Claude, Gemini, local Ollama and more), or call it from an MCP client such as Claude or Cursor.
- **Respects players**: builds only on empty ground, keeps a margin from player buildings and never touches your
  stuff; mark build areas with the `[AI_ZONE]` map tag and no-go areas with `[NO_AI]`.
- **Multiplayer-ready**: stays deterministic in multiplayer; real-client multiplayer and reconnecting mid-build have
  been tested.
- **Broad coverage**: from a burner-phase start from nothing, through fluids, trains, beacons and nuclear power, to
  Space Age rockets, space platforms and the other planets.

## What it has done in real games

All of the following were achieved in the real game (Windows dedicated server + graphical client, Factorio 2.1.24),
not in an offline simulation:

- **From nothing to automated red science**: on a map without biters, starting from nothing, the AI mined coal,
  built a power plant and laid out production lines, reaching a steady ~0.31/s of automated red science. The player
  only ever talked in chat.
- **Seed mall and green science**: an 11-station building-material mall went up in 74 seconds; from then on, belts,
  inserters, poles and assemblers used for construction came from the mall instead of being hand-crafted. The green
  science line works and labs consume automatically produced red and green science. Later research reuses the
  existing red and green science lanes instead of building duplicate lines, finishing Automation 2, Military 2,
  Logistics 2 and Engine in a row.
- **Defenses**: on a map with biters, it placed gun turrets around its production on the spot, resupplied ammo and
  rebuilt destroyed turrets; red science production ran uninterrupted for 45 minutes.
- **Space Age**: a rocket silo, a space platform with its supply station, a white science platform, a solar field,
  beacon arrays and nuclear power were all built in real games on Nauvis.
- **Multiplayer**: CRCs matched with real clients connected, and disconnecting and rejoining mid-build caused no
  problems.

Known limitations: on maps with biters, if the early base is placed too close to a nest, it gets torn down; the green
science line currently runs at about 0.2/s, limited by electronic circuit supply.

## Architecture (frozen Lua mod + Python strictly lower-triangular layers `L0`–`L9`)

| Layer | Package | Core components and responsibilities |
|---|---|---|
| **Lua mod (frozen)** | `mod/factorio_ai_bridge/` | RCON JSON-RPC (`/fai` keeps achievements), safe build queue (ghost / character / sandbox), event ring buffer, inventory audit of existing builds, multiple virtual engineers and operations on 5 planets / space platforms |
| **$L_0$ `core`** | `server/core/` | Config loading (`config`), idempotent chunked RCON bridge (`rcon_client`), basic ops CLI (`cli`), shared types (`utils`) |
| **$L_1$ `rules`** | `server/rules/` | Physics profiles for 5 planets + platforms (`surface_ctx`), static + live hot-synced game data (`gamedata`), tech tree and tiers (`tech`) |
| **$L_2$ `perception`** | `server/perception/` | Live grid perception (`PerceptionEngine`), immutable capability profile (`CapabilityProfile`), debounced event watcher (`EventWatcher`), ≤500-token dashboard compression and measured lane throughput |
| **$L_3$ `world`** | `server/world/` | **Single source of truth `WorldStore`** (one file per planet, `<state_root>/worlds/<surface>.world.json`): fixed-boundary `SpatialRegistry` (`DistrictLease` / `ExternalPort` / `CorridorLease`), `FlowLedger`, `PowerLedger`, `AssetLedger`, `SwarmLedger`, `Plan` / `ExecUnit` / `DeferredHook`, with a serialized write lock and 5 atomic invariant guards |
| **$L_4$ `geometry`** | `server/geometry/` | **Pure-function geometry and solver layer (no disk/network I/O, no `world` dependency)**: `solver`, 33 `templates/*`, belt/pipe/rail/drone `routers/*`, `bus_layout`, `terrain_math`, `upgrade_math`, `module_fit` |
| **$L_5$ `planning`** | `server/planning/` | Fixed-boundary bus district compiler (`BusDistrictCompiler`, with overflow detection and automatic new districts), `DistrictPlanner`, `BotMallCompiler`, `QualityCompiler`, `PlatformCompiler`, `NuclearCompiler`, `ResearchCompiler` |
| **$L_6$ `logistics`** | `server/logistics/` | **Read-only access to `SpatialRegistry` and `ExternalPort`**: mining (`MiningLogistics`), fluids (`FluidLogistics`), direct/elevated rail (`DirectRailLogistics`), double-track right-hand-drive trunk lines (`RailNetworkLogistics`), hexagonal robot networks (`RoboLogistics`), interplanetary shipping (`InterplanetaryLogistics`) |
| **$L_7$ `operations`** | `server/operations/` | Contract evolution transactions (`EvolutionService` / `EvolutionProposal`: power top-up first + limiter retuning + C1 asset checks), defenses and hazard protection on every planet (`defense/`), terrain levelling (`terrain_ops`) |
| **$L_8$ `execution`** | `server/execution/` | Unified execution engine (`ExecutionEngine` + `Barrier` + `DeferredHookDispatcher`), composable runtime (`FactoryRuntime`), upgrades of existing builds (`RetrofitService`), multi-engineer dispatch (`SwarmDispatcher`, strictly respecting C5 player sovereignty), standalone Phase-0 burner bootstrap (`BurnerBootstrap`) |
| **$L_9$ `interface`** | `server/interface/` | **Single `ToolRegistry` (14 orthogonal primitive tools)**, `mcp_server` (stdio) generated from it, always-on natural-language `agent_loop` (woken by `@ai` chat), top-level CLIs (`fai` / `fai-mcp` / `fai-agent`) |

Global safety constraints (Cs): **$C_1$ No damage** (builds only on empty ground or over trees/rocks, keeps at
least `human_margin >= 2` tiles from player buildings — adjustable live in game — strictly avoids `[NO_AI]`, never
removes or modifies player entities), **$C_2$ Multiplayer determinism**, **$C_3$ No cheating by default, and `/fai`
keeps achievements**, **$C_4$ Engine physics** (pipe segments ≤320 tiles, no stone bricks on Aquilo and heating is
mandatory, no walls in Gleba defenses), **$C_5$ Player sovereignty over virtual engineers** (never silently adds
more), **$C_6$ ≤500-token dashboard and a serialized write lock**.

- Docs: [User guide](docs/en/USER_GUIDE.md) · [Agent deployment and tool reference](docs/en/AGENT_GUIDE.md) ·
  Architecture blueprint [`docs/AXIOMATIC_DESIGN_BLUEPRINT.md`](docs/AXIOMATIC_DESIGN_BLUEPRINT.md) (Chinese) ·
  Subsystem design and in-game test records [`docs/FEATURES.md`](docs/FEATURES.md) (Chinese)

---

## Quick start (3 steps in 60 seconds)

Requires Python 3.11+ and Factorio `2.1` (base game or Space Age).

- **If you'd rather not use the command line**: on Windows, double-click
  [`scripts/setup_windows.bat`](scripts/setup_windows.bat); on macOS / Linux, run `./scripts/setup.sh`. It creates the
  virtual environment, installs and enables the mod, generates the RCON and config files, and prints the MCP config.
- **Three steps on the command line**:

```bash
# Step 1: install the Python commander and CLI tools
git clone https://github.com/saudademjj/factorio-ai-commander.git && cd factorio-ai-commander
python -m venv .venv
.venv/bin/pip install -e .                 # Windows: .venv\Scripts\pip install -e .

# Step 2: install and enable the mod, generate RCON/config files, print or write the MCP config
.venv/bin/fai setup                        # Windows: .venv\Scripts\fai setup
# Fully non-interactive (also enables local RCON in the game client and writes the Claude Desktop / Cursor config):
# .venv/bin/fai setup -y --enable-client-rcon --write-mcp claude-desktop
```

**Step 3**: open Factorio → **Multiplayer → Host saved game** (no dedicated-server commands needed), then run a
self-check in the terminal:

```bash
.venv/bin/fai doctor                       # Windows: .venv\Scripts\fai doctor
```

Once everything shows a green `[OK]`, you can give the AI orders from Claude, Cursor or any MCP client.

- **In-game controls**:
  - In Factorio's own **Settings → Mod settings → Map**, adjust the build mode (`ghost` / `character` / `instant`),
    the safety margin (`fai-human-margin`), and the AI character's auto-restock / hand-crafting / self-defense /
    respawn delay. Changes apply immediately, no restart needed.
  - Type `/fai-status` in chat to see the mod version, the AI character and build progress at any time; type
    `/fai-help` for how to use the `[AI_ZONE]` / `[NO_AI]` / `[TAP:item]` map tags.
  - To **give orders by typing `@ai <anything>` in game chat without leaving the game**, run
    `.venv/bin/fai agent`. It works with OpenAI / DeepSeek / Claude / Gemini / OpenRouter / local Ollama, mounts the
    same **14 orthogonal primitive tools** from the single `ToolRegistry` as the MCP server, and responds within
    seconds to `@ai` chat and to attack / low-power alerts.
  - Commands go through the `/fai` channel by default (`transport = "fai-command"`), which **does not disable
    achievements**.
- **Sharing for multiplayer / packaging in the official mod format**: run `fai pack-mod` to produce a standard
  `factorio_ai_bridge_<version>.zip` in `dist/`, ready to drop into a `mods/` folder or send to friends.

> Sections 1–4 below cover manual configuration, dedicated servers and multiplayer CRC details. Read them as needed.

---

## 1. Manual install of the Python side

Requires Python 3.11+.

```bash
cd factorio-ai-commander
python -m venv .venv
.venv/bin/pip install -e ".[dev]"          # Windows: .venv\Scripts\pip install -e ".[dev]"
```

Copy `server/config.example.toml` to `server/config.toml` and edit as needed. Environment variables override the
config file:

| Variable | Purpose |
|---|---|
| `FAI_CONFIG` | Path to the config file |
| `FAI_RCON_HOST` / `FAI_RCON_PORT` | RCON address, default 127.0.0.1:27015 |
| `FAI_RCON_PASSWORD_FILE` | Read the RCON password from a file (recommended) |
| `FAI_RCON_PASSWORD` | Give the password directly |
| `FAI_BUILD_MODE` | `ghost` (default: places ghosts for players or construction robots to build) / `character` (the AI character places items only if it has them in its inventory) / `instant` (spawns entities directly; sandbox only) |
| `FAI_TRANSPORT` | `fai-command` (**default**, the mod's own `/fai` command, **keeps achievements**) / `silent-command` (the first use disables achievements for that save) |
| `FAI_STATE_FILE` | Path used to locate the state root (default `server/base_state.json`); `WorldStore` atomically writes a full snapshot per planet to `<state_root>/worlds/<surface>.world.json` |
| `FAI_RAIL_FALLBACK` / `FAI_RAIL_ESCALATION_DIST` | Fall back to 1-N-1 trains when belts/pipes deadlock in dense areas or exceed a distance (default `500` tiles) |
| `FAI_LOGISTICS` | Preferred logistics mode for production lines: `auto` (bulk goods by bus/train; complex multi-input lines, malls and islands by bots) / `bus` / `bot` |
| `FAI_MAX_ENGINEERS_PER_PLANET` | Safety cap on virtual AI engineers per planet (default `8`; how many to run and what they do is entirely up to the player) |

## 2. Link the mod into the game's mods folder

The mod folder must be named `factorio_ai_bridge`. Link it rather than copying it, so code changes take effect when you
reload the save.

**Where the mods folder is**: check `config-path.cfg` in the game folder. With
`use-system-read-write-data-directories=true` it is `%APPDATA%\Factorio\mods`; with `false` (portable install) it is
`mods` inside the game folder, e.g. `D:\game\factorio\mods`.

Windows (directory junction, no admin rights needed):

```bat
mklink /J "D:\game\factorio\mods\factorio_ai_bridge" "C:\path\to\factorio-ai-commander\mod\factorio_ai_bridge"
```

Linux:

```bash
ln -s "$PWD/mod/factorio_ai_bridge" ~/.factorio/mods/factorio_ai_bridge
```

macOS:

```bash
ln -s "$PWD/mod/factorio_ai_bridge" ~/Library/Application\ Support/factorio/mods/factorio_ai_bridge
```

Then enable "Factorio AI Bridge" in the game's mod manager. `info.json` declares `factorio_version: "2.1"`; 2.1
rejects mods marked as 2.0.

**Multiplayer**: the mod is not published on the official mod portal, so every player who joins must put the same
version of the mod in their own mods folder, or they can't join. All of the mod's state lives in `storage` and only
changes inside game events, so it doesn't cause desyncs.

Verified in the real game (2.1.24, a dedicated server plus a second graphical client on the same machine over
loopback; the client was driven by a script with nobody at the keyboard):
- With the client online, a full plan ran from scratch (instant), followed by a forced CRC check;
- While the AI engineer was building in character mode (task still running, character walking), the client rejoined
  (downloaded the map, caught up), followed by two forced CRC checks;
- Throughout, the server sent the map to the two peers only twice (first connection and rejoin), and neither side
  logged a desync;
- A player standing on a tile to be built (instant mode): the AI waits 10 seconds and places it once the player moves
  away; if they don't, it records a conflict and does not push the player away;
- Buildings placed by a player (via the player's `build_from_cursor` in a script): the AI does not place anything
  within the 2-tile margin (`human_margin`);
- Ghosts placed by the AI (8 entities) and then built by the player by hand or by the player's personal robots are
  all recorded as AI buildings (marked as AI in the map scan, not as human buildings).

Not tested: real networks (across machines, latency, packet loss, firewalls); the client's own input (apart from
joining and leaving, no keyboard or mouse input); players talking to the AI in chat; non-admins using `/fai`.
Re-test script: `tools/verify_mp.py` (`crc` / `player` / `shot`).

When joining yourself, you can leave your own mods folder alone and point the launch arguments at a folder that
contains this mod (this exact form wasn't tested; the tests also passed a separate `--config`):

```bat
D:\game\factorio\bin\x64\factorio.exe --mod-directory C:\path\to\mods-with-bridge --mp-connect SERVER_IP:34197
```

## 3. Enable RCON

### Option A: dedicated server (recommended, easiest for multiplayer)

```bat
scripts\start_factorio_rcon.bat D:\saves\my-world.zip 27015 34197
```

```bash
scripts/start_factorio_rcon.sh ~/saves/my-world.zip 27015 34197
```

- The first run generates a random password in `server/rcon.pw` (ignored by `.gitignore`); the commander reads it
  via `FAI_RCON_PASSWORD_FILE`;
- RCON only listens on `127.0.0.1` and is not exposed to the LAN;
- You and your friends join from the game with "Multiplayer → Connect to address", using `THIS_MACHINE_IP:34197`;
- The game folder defaults to `D:\game\factorio`; change it with the `FACTORIO_DIR` (Windows) / `FACTORIO_BIN`
  (Linux/macOS) environment variable.

### Option B: "Host game" from the game client

In the `[other]` section of the game's `config.ini`, set:

```ini
local-rcon-socket=127.0.0.1:27015
local-rcon-password=your-password
```

Then start the map in game with "Multiplayer → Host saved game". This option requires editing the client's config
file; the project's own tests only used option A.

## 4. Configure an MCP client

The MCP server uses stdio; the entry point is `python -m server.interface.mcp_server` (after installing, you can also
use the `fai-mcp` command). It starts even when the game isn't running and only connects on the first tool call.

**Claude Code**:

```bash
claude mcp add factorio --env FAI_RCON_PASSWORD_FILE=/path/to/factorio-ai-commander/server/rcon.pw -- /path/to/factorio-ai-commander/.venv/bin/fai-mcp
```

**Claude Desktop or any client that reads a JSON config** (Windows example):

```json
{
  "mcpServers": {
    "factorio": {
      "command": "C:\\path\\to\\factorio-ai-commander\\.venv\\Scripts\\python.exe",
      "args": ["-m", "server.interface.mcp_server"],
      "env": {
        "FAI_CONFIG": "C:\\path\\to\\factorio-ai-commander\\server\\config.toml",
        "FAI_RCON_PASSWORD_FILE": "C:\\path\\to\\factorio-ai-commander\\server\\rcon.pw"
      }
    }
  }
}
```

Logs go to stderr only; stdout is the protocol channel.

## 5. Tools (14 orthogonal primitive tools)

Both the MCP stdio schema and the `fai agent` tool set are generated from the single
`server.interface.registry.ToolRegistry`. All parameters are strictly validated by Pydantic, and a missing parameter
or invalid enum value immediately returns a precise correction hint. See the
[Agent guide](docs/en/AGENT_GUIDE.md) for full parameter details.

| # | Tool | Layer | Actions / scope |
|---|---|---|---|
| 1 | `world_observe(scope, params)` | $L_2/L_3$ | `scope`: `dashboard` (≤500-token dashboard) / `resources` / `audit` (inventory of existing builds) / `supply_points` / `map_tags` / `lane_spare` (measured spare throughput) / `planet_status` / `hazard_status` / `surfaces` / `districts` / `capability` (immutable capability profile) |
| 2 | `world_events(action, max_events)` | $L_2$ | `action`: `poll` / `summary` — fetch debounced chat, build done / out of materials, under attack, research finished and planetary hazard events |
| 3 | `world_context(action, surface, district, params)` | $L_3$ | `action`: `switch_surface` (isolated switching between 5 planets + space platforms) / `list_districts` / `create_district` (open a separate fixed-boundary industrial district) / `switch_district` / `init_bus` (auto-site and initialise a main bus) |
| 4 | `calc_ratio(product, rate, ...)` | $L_4$ | Pure ratio solver: machine counts, input rates, belt usage, modules and the 2.1 beacon `1.5/√n` diminishing returns, power estimate |
| 5 | `plan_factory(goal_type, spec)` | $L_5$ | `goal_type`: `production` (full chains for 193/193 base-game and 285/285 Space Age products) / `research` (up to 12 science packs, including `biolab`) / `nuclear` (40/160/480 MW + spent-fuel loop) / `mall` (4 tiers of bot malls) / `bot_cell` / `quality_upcycle` (standalone quality upcycling block) / `smelting` / `module` / `high_beacon` (4–8 beacon sandwich arrays) / `molten_foundry` / `power` (all 7 planetary power plant types) |
| 6 | `plan_logistics(kind, spec)` | $L_6$ | Read-only `SpatialRegistry` and `ExternalPort`; `kind`: `mining` / `check_mines` / `rail_direct` (solid/fluid/3D elevated 1-N-1 trains) / `rail_station` / `rail_segment` / `rail_dispatch` (RHD double-track multi-train trunk network with low-fuel interrupts) / `robonet` (convex hexagonal drone network) / `trains_status` / `rail_network_status` |
| 7 | `plan_terrain(area, tile_item, build_mode)` | $L_7$ | Planet-aware tiling for `area=[x0,y0,x1,y1]` (`landfill` / `foundation` / `artificial-*-soil` / two-stage `ice-platform` + `concrete` on Aquilo; `stone-brick` is forbidden) |
| 8 | `plan_defense(action, spec)` | $L_7$ | `action`: `plan` (gun / laser / flamethrower / Tesla / rocket / railgun / artillery turrets, no walls on Gleba, lightning protection on Fulgora, heating towers against freezing on Aquilo) / `demolisher_killbox` / `status` / `resupply` / `repair` / `maintain` |
| 9 | `evolve_factory(action, spec)` | $L_7$ | Ledger-driven transactions on existing builds (through `EvolutionService`: checks the `PowerLedger` 95% margin, `FlowLedger` 1.15× auto-limiting and C1 asset ownership, then commits to `WorldStore`); `action`: `upgrade_research` / `plan_upgrade` / `upgrade_factory` / `plan_modules` / `fill_modules` / `plan_beacons` / `add_beacons` / `add_gas_sink` / `add_meters` |
| 10 | `space_ops(action, spec)` | $L_5/L_6$ | `action`: `plan_platform` / `launch_platform` / `status` / `set_schedule` / `setup_route` (one-step interplanetary shipping setup) / `quotas` / `quota_add` |
| 11 | `execute_plan(plan_id, options)` | $L_8$ | Unified execution engine (`Barrier` sync + `DeferredHook` follow-up on completion); `options.action`: `run` (default) / `ghost_status` / `activate_trains` / `set_research` / `flush_hooks` |
| 12 | `bootstrap_starter(stage, options)` | $L_8$ | Standalone Phase-0 burner bootstrap from nothing (`power` / `red_science`); once powered, hands over a `DistrictLease(kind="starter")` to `WorldStore` in one step |
| 13 | `manage_engineers(action, spec)` | $L_8$ | Strictly enforces the $C_5$ player-sovereignty guard; `action`: `status` / `configure` / `spawn` / `add` / `assign` / `remove` / `control_agent` |
| 14 | `chat_player(message)` | $L_0/L_9$ | Post plans, build progress and alerts to players in game chat |

> Design notes and in-game test records for each subsystem (auto-planning, mining supply, fluids, Space Age, defenses,
> trains and more) are in [`docs/FEATURES.md`](docs/FEATURES.md) (Chinese).

## Roadmap

"See …" in the table refers to the section of the same name in [`docs/FEATURES.md`](docs/FEATURES.md) (Chinese).

Goal: build whatever production line you ask for, efficiently (with modules on top), with detailed planning that
makes use of game mechanics, keep upgrading existing lines as research progresses, and set up trains too.

| Stage | Scope | Status |
|---|---|---|
| Multi-input lines, mining supply, shared coal line, crossing the bus | Up to 4 inputs per module (multi-ingredient assembly extended to **8**), raw ore onto the bus, heavy-oil export, Kovarex loop | Done. An offline full-coverage scan of all **185 / 185** solid craftable items in base 2.1 has 0 failures; heavy-oil barrels (including across the cross pipe), the 8-ingredient spidertron and the Kovarex loop passed in game (`sa-m2a.zip`) |
| Full base-game 2.1 coverage | Base-game satellite → white science loop (4-input silo launching automatically + landing pad), nuclear spent-fuel reprocessing loop, self-sufficient coal liquefaction refinery block (`oil_source="coal"`), 7/7 pure fluid outputs (`fluid_tank`), dual-output barrel emptying, `solid_fuel` route, and modules on new green circuit / refinery builds | Done and passed in game (mod 0.1.21, standalone base-game `base 2.1.24` test server): offline, **193 / 193** base-game products (185 solids + 7 pure fluids + white science) with 0 failures; on one bus in game: automatic satellite launches feeding white science onto the bus (176 packs), lubricant from coal liquefaction with 0 pumpjacks (248.09, gated at 5,000 heavy oil), U-238 recovered from reprocessing onto the bus, modules on new direct-insertion green circuits and dual-output water barrel emptying — 0 bus collisions, one power grid |
| Fluids: basic oil processing, plastic, sulfur, blue science | Pipe pathfinding, automatic pumps, pipe network size limits, vertical underground pipes across the bus | Done; a pipe from a natural northern lake across the bus passed in game (`water=16,095.36`, `sa-m3a.zip`) |
| A In-place upgrades + upgrade prompts when research finishes | See "在位升级" (in-place upgrades) | Done |
| B Modules | The solver accounts for module effects, new lines get modules, and existing lines get modules based on their status and output statistics; see "插件" (modules) | Done |
| C Completing the oil chain | Advanced oil processing and cracking, sulfuric acid, lubricant, heavy-oil export, batteries (needed for purple and yellow science); add pumpjacks as needed; see "油线补全" and "自给块与车道截短" | Battery line, refinery-block excess-gas outlet and heavy-oil export across the cross pipe all passed in game; with self-sufficient blocks + lane trimming, yellow science on a new map reached 0.129/s in game (planned 0.1/s, full-speed design 0.179/s, bottlenecked on petroleum gas) |
| D Beacons and scale | Beacon templates (including 3×3 electric furnace smelting / steel), solar / nuclear, Kovarex enrichment, multiple belts of the same item; delivered as D1–D4 plus later electric furnace / Kovarex work | All passed in game: D1 multiple belts (10 gears/s on a new map); D2 solar field (day/night measurements matched, 5 MW connected); D3 beacons (12 beacons and 28 machines retrofitted with 0 error, a new beaconed chain at a steady 0.504/s); D4 nuclear (a full 160 MW chain with split uranium mining and double-row sulfuric acid, centrifuge splitting/overflow, natural U-235 ignition, 16 heat exchangers and 32 turbines on the grid plus spent-fuel extraction; a standalone 40 MW block also passed); 3×3 electric furnace smelting / direct-insertion steel with beacons (11/11 furnaces with 0 error, real output with 0 coal) and the Kovarex loop (7 net U-235 over 18 cycles, 0 contamination) passed in game |
| Main bus vs. terrain | Narrow water / cliffs: lanes go underground; choose the origin by how far east the bus can run; treat ungenerated chunks as obstacles; inlets must be reachable; switch ore patch when supply isn't connected; add a power plant when a new bus has no generator; fill wide lakes and blow up wide cliffs as needed; see "总线对付地形" and "宽湖、宽悬崖" | On a default map without terraforming: a new bus on a cliff belt brought its own power plant, red science 0.500/s; automatic origin selection matched expectations, red science 0.501/s; 9 lakeside slots skipped because of their inlets; an 83-tile lake had only the 884 lane-belt tiles filled, red science across the lake 0.499/s; a 68-tile cliff belt had 20 cliffs blown up and the lanes crossed it; terraforming in character / ghost mode passed unit tests; switching ore patches for supply has offline tests only; material sourcing not done (instant mode doesn't consume items; ghost / character mode relies on scripts placing chests) |
| Defenses and fortifications | Gun / laser / flamethrower turrets around AI production on the spot (a full ring near nests, tiered one-sided defense farther away), continuous walls / gates / radar, loading ammo on completion, upgrading ammo types, automatically rebuilding destroyed entities in place and one-command maintenance (`plan_defense(action="maintain")`); mining and fluid water-source sites avoid nests (`nest_clear=128`); see "防线和防御工事" and "矿场选址避开虫巢与分级设防" | Done and passed in game with zero cheats (mod 0.2.0, Factorio `2.1.24` base-game standalone server `27125`, `build_mode="character"`, `allow_cheats=False`): `solar-1` finished with no oscillation + 21/21 rounds of blue science / oil / modules all succeeded + **58 turrets** at 5 positions (27 gun / 24 laser / 7 flamethrower, 0 power or fuel shortages, `dup_steps=0` over 3 dedup rounds) + the AI character auto-respawning 10 s after death and keeping its tasks + 24 biter waves wiped out with no losses (`kills: 135→159`) + rebuilding after real combat damage, repairing 6 turrets and **27/27 (100%) upgraded to piercing ammo** in one pass (95.7 s; idle run 7.0 s) + 462 blue science actually produced and `toolbelt` researched — 0 bus collisions, one power grid, 13,072 items actually carried from supply chests |
| F Train logistics | 2.1 `curved-rail-a/b`, `LuaRailEnd` / `LuaSchedule`, 1-N-1 bidirectional trains from a remote loading station to an unloading station at the bus, power along the track and `plan_logistics(kind="trains_status")`; see "火车物流" | Done and passed in game (mod 0.1.19, `sa-f1a.zip`): a natural copper patch 579.6 tiles away, 472 tiles of rail including 2 exact 90° curves, 15/15 mining drills joined to main grid `#5`, a 1-2-1 train fully loaded with 4,000/4,000 copper ore unloaded onto the bus and returned automatically for a second trip; double-track multi-train signalled networks, fluid wagons and delayed train activation in `ghost` / `character` mode are covered by later unit tests |
| Fluids across the bus and large `ghost` robot plans | Vertical underground pipes across the bus to reach water / oil on the other side; step-by-step sync waits in `ghost` mode + map scans recognising AI ghosts + `execute_plan(options={"action": "ghost_status"})`; see "流体管道跨总线与 ghost 机器人网大计划" | Done and passed in game (mod 0.1.20, `sa-m3a.zip`): a pipe across the bus from a natural northern lake filled with 16,095.36 water, followed by 4 modules / 4 lanes built across columns with 0 collisions; a 4-step beaconed fast-inserter plan in `ghost` mode issued 641 ghosts + 5 module proxies in 4.8 s, real construction robots built and claimed 100% of them (`ai=598, human=0`), 0 bonus error, limiter red lines intact, 4 tiers automatically put into production |
| Full Space Age coverage (mod 0.2.0) | All 5 planets + armed space platforms across three goals: 285/285 production lines, 5/5 Space Age science packs, 14/14 fluids, 4 planetary power plants, defenses against all enemies and hazards (Tesla / rocket / railgun / artillery / demolishers / pentapods / lightning / freezing), tiling on every terrain and 3D elevated rail, 3 tiers of armed ships; see "太空时代（Space Age）全行星 100% 覆盖" | Done and passed in game (mod 0.2.0, Factorio `2.1.24` standalone Space Age server): offline **285/285** products with 0 failures; in game, 5 planets + 3 tiers of armed platforms **45/45 checks passed (61.25 s)**, all 12 Space Age templates built with 0 conflicts, 100% lightning protection on Fulgora and 3D elevated rail across shallow oil ocean, a wall-less Gleba defense killed 8 pentapods, two-stage tiling on Aquilo thawed to 0, 3 tiers of armed platforms with zero failed respawns |
| Production efficiency and footprint optimisation + 10-layer axiomatic decoupling | 4 compaction optimisations (a native unified scrap-sorting hub on Fulgora + heavy-oil ocean cracking with zero fake ore, dynamically pruned corridors for the 5 big Space Age machines, automatic folding of very long lines at `max_height=64` with 2D lab matrices, `blocks=True` dedup of shared intermediates) + the MIT axiomatic design with 10 strictly lower-triangular layers (`server/core`–`server/interface` + single source of truth `WorldStore` + 14 orthogonal primitive tools) + a 60-second setup CLI (`fai setup` / `doctor` / `pack-mod`) and native bilingual mod settings | Done and passed a **192/192** full-plan `BusManager` mounting stress test (0 errors): Fulgora electromagnetic science at 1.0/s, bus length **759 → 239 tiles (-68.5%)**, footprint **10,196 → 3,822 (-62.5%)**, 0 fake ore, 0 refinery blocks; total footprint of 20 Space Age templates **-35.5%**; base-game yellow science bus length **-25.8%**; 30/s green circuits max height **248 → 46 tiles (-81.5%)** |
| Burner bootstrap from nothing + end-game polish | A real no-cheat burner-phase bootstrap from nothing (`bootstrap_starter` Phase-0: mining coal through to power and a red science lab, handed over to `WorldStore` in one step once powered); research productivity bonuses (`productivity_bonus`) and catalyst mass conservation; **2×2 (480 MW) nuclear plant** with fuel-saving control based on the reactor temperature limit (`smart_fuel`); fluid wagon rail (`fluid-wagon` + pump / tank stations), delayed train activation in `ghost` / `character` mode (`DeferredHook` / `execute_plan(options={"action": "activate_trains"})`) and paired bidirectional signals on straight track; one-step interplanetary shipping (`space_ops(action="setup_route")` + `platform_requests`) | Done and fully covered by automated unit tests and the 4 axiomatic architecture guards (the 14 orthogonal primitive tools in the single `ToolRegistry` are 100% aligned between MCP and `fai agent`; 0 forbidden patterns across 11 Lua files) |
| E Rocket silo + space platforms | Rocket parts (in Space Age: 1 low density structure, 1 processing unit and 1 rocket fuel each; 50 parts per rocket), space platforms, white science; moved ahead of D2–D4 and F; split into E1 silo, E2 space platform, E3 white science platform and landing pad; see "火箭发射井" | E1 built in game; the silo stopped after accumulating parts for two rockets (first window 0.025–0.03 parts/s against a plan of 0.05; steady state not measured). A coal shortage in smelting along the way turned out to be the root coal mine of the tapped coal chain running dry; it was re-mined and recovered, and site selection now considers reserves and `plan_logistics(kind="check_mines")` reports patches about to run dry. E2 space platform passed in game: in the first round, supply station materials were topped up by script; after adding intermediate-product limiting and measured lane spare capacity, a second round had all materials produced by production lines, the platform built and the collectors working. E3 white science platform passed in game: about 0.38 white science/s landing on the pad and onto the bus. A lab chain consuming 6 science packs (including white) passed in game at about 0.1/s. Quota-based release at the supply station (release by item count) passed in game: the whole list was collected in exact quantities, only 2 extra electric furnaces were made, and belts no longer jam |

## Tests

```bash
.venv/bin/python -m pytest -q    # full automated test suite, including the architecture layering guards
```

What each test file covers, the in-game verification scripts, and the design and in-game records for each subsystem
are in [`docs/FEATURES.md`](docs/FEATURES.md) (Chinese).

## Contributing

All kinds of help are welcome: bug reports, suggestions, production templates, docs and in-game testing.

- Before you start, read the [contributing guide](CONTRIBUTING.en.md). It covers the development setup, layering
  rules, Lua mod caveats and PR requirements.
- Use the [issue templates](https://github.com/saudademjj/factorio-ai-commander/issues/new/choose) for bug reports and
  suggestions. English is welcome.
- Please follow the [Code of Conduct](CODE_OF_CONDUCT.en.md).
- Report security issues privately as described in the [security policy](SECURITY.en.md); don't open a public issue.

## License

The code is released under the [MIT](LICENSE) license. Factorio and its assets belong to Wube Software; this project
is not affiliated with Wube Software, and you need your own copy of the game.
