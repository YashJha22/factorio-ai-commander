# Factorio AI Commander — Agent Guide: Usage, Deployment and Installation

[简体中文](../AGENT_GUIDE.md) · **English**

> This document is for **AI agents**: both the ops/coding agents that deploy the environment and the AI engineer
> agents that control the game through MCP / `fai agent`.
> Applies to: `factorio-ai-commander` (10 strictly lower-triangular layers following MIT axiomatic design) / mod
> `factorio_ai_bridge` / Factorio `2.1` (base game + Space Age).

---

## 1. Architecture and core capabilities (MIT axiomatic design, L0–L9)

Factorio AI Commander follows **MIT axiomatic design (Axiom 1: independence + Axiom 2: information)**. The Python
commander is split into a strictly one-way acyclic DAG of 10 layers (`L0`–`L9`, enforced by AST guards in
`tests/test_architecture_axioms.py`); the Lua mod, already verified as strictly lower-triangular, is frozen; and a
single `ToolRegistry` exposes **14 domain-orthogonal, strictly typed primitive tools** to the LLM (`mcp_server` and
`agent_loop` are both 100% generated from it):

| Layer | Package | Core components and responsibilities |
|---|---|---|
| **Lua mod (frozen)** | `mod/factorio_ai_bridge/` | RCON JSON-RPC (`/fai` / `remote.call`), safe build queue, event ring buffer, scan of existing factories, multiple virtual engineers and operations on 5 planets / space platforms |
| **L0 `core`** | `server/core/` | `config` (config loading), `rcon_client` (idempotent chunked RCON bridge), `cli` (`setup` / `doctor` / `pack-mod`), `utils` |
| **L1 `rules`** | `server/rules/` | `surface_ctx` (physics profiles for 5 planets + platforms), `gamedata` (static + hot-synced prototypes), `tech` (tech tree and tiers) |
| **L2 `perception`** | `server/perception/` | `scanner` (`PerceptionEngine`), `capability` (immutable `CapabilityProfile`), `watcher` (`EventWatcher`), `compressor` (≤500-token dashboard), `lane_audit` |
| **L3 `world`** | `server/world/` | **Single source of truth `WorldStore`** (`SpatialRegistry` fixed-boundary districts and external ports + `FlowLedger` rate contracts + `PowerLedger` 95% margin + `AssetLedger` AI ownership + `SwarmLedger` + `Plan` / `ExecUnit` / `DeferredHook`) |
| **L4 `geometry`** | `server/geometry/` | **Pure-function geometry layer (no I/O, no `world` / RCON dependency)**: `solver`, 33 `templates/*`, belt/pipe/rail/drone `routers/*`, `bus_layout`, `terrain_math`, `upgrade_math`, `module_fit` |
| **L5 `planning`** | `server/planning/` | `BusDistrictCompiler` (fixed-boundary `DistrictLease`, opening new districts automatically on overflow), `DistrictPlanner`, `BotMallCompiler`, `QualityCompiler`, `PlatformCompiler`, `NuclearCompiler`, `ResearchCompiler` |
| **L6 `logistics`** | `server/logistics/` | **Read-only `SpatialRegistry` and `ExternalPort`**: `MiningLogistics`, `FluidLogistics`, `DirectRailLogistics`, `RailNetworkLogistics` (RHD double track), `RoboLogistics`, `InterplanetaryLogistics` |
| **L7 `operations`** | `server/operations/` | `EvolutionService` (`EvolutionProposal` power-grid + limiter contract transactions), defenses for every planet in `defense/`, `terrain_ops` |
| **L8 `execution`** | `server/execution/` | `ExecutionEngine` (`ExecUnit` + `Barrier` + `DeferredHookDispatcher`), `SwarmDispatcher` (strictly respecting C5 player sovereignty), standalone Phase-0 `BurnerBootstrap` (handed over to `WorldStore` in one step once powered), composable `FactoryRuntime` |
| **L9 `interface`** | `server/interface/` | The single `ToolRegistry` (14 primitive tools), `mcp_server` generated from it, `agent_loop`, top-level `cli` |

### Capabilities and single-source-of-truth persistence

- **Recipe coverage**: all **193/193** products in base game `2.1` (185 solids + 7 pure fluids + base-game satellite
  white science); all **285/285** Space Age products, each planet's science packs, 14/14 fluids, power plants and
  terrain on 5 planets, and 5 tiers of space platforms.
- **Single source of truth `WorldStore`**: the 6 scattered legacy JSON files are gone; each planet/platform surface is
  written atomically as a single snapshot:
  ```text
  <state_root>/worlds/<surface>.world.json   # schema_version = 2
  ```
  Every write must go through the `WorldStore.commit(tx)` serialized lock and 5 atomic invariant checks:
  1. No spatial overlap (no district collisions, external corridors never pass through impassable districts,
     strict avoidance of `[NO_AI]` and `human_margin >= 2`);
  2. Balanced rate contracts (`meter_enforced=True` is forced when machines at full speed exceed 1.15× the contract
     rate and circuits are available);
  3. A 95% power-grid safety margin (a power top-up step is added first when exceeded);
  4. Unique ownership of AI assets (C1: never modify, upgrade or remove any player entity);
  5. Player sovereignty over multiple engineers (C5: never create virtual engineers or silently add more without the
     player's explicit permission).
- **Hot-synced game data**: before planning and execution, real recipes, machines, modules and the tech tree are
  exported from the running game; offline it falls back to `server/data/base_2_1.json` / `space_age_2_1.json`.

---

## 2. Deployment and automated installation

### 2.1 Prerequisites

- **Python**: `>= 3.11` (core dependencies: `pydantic>=2.6`, `mcp>=1.2`, `numpy>=1.26`, `scipy>=1.11`; test
  dependency: `pytest>=8`).
- **Factorio**: `2.1.x` (`base >= 2.0.0` and optional `? space-age`).

### 2.2 One-step automated deployment (recommended)

```bash
# 1. Create an isolated virtual environment and install the editable package and CLI entry points
python3 -m venv .venv
.venv/bin/pip install -e .        # to run tests, use: .venv/bin/pip install -e ".[dev]"

# 2. Non-interactive one-step setup: install and enable the mod, generate rcon.pw and config.toml
.venv/bin/fai setup -y

# Also enable local RCON in the game client and write the MCP config (claude-desktop | cursor):
.venv/bin/fai setup -y --enable-client-rcon --write-mcp cursor
```

You can also call the platform bootstrap scripts directly:
- **macOS / Linux**: `./scripts/setup.sh -y --enable-client-rcon`
- **Windows**: `scripts\setup_windows.bat -y --enable-client-rcon`

Repackage the mod zip in the official format:
```bash
.venv/bin/fai pack-mod                  # writes dist/factorio_ai_bridge_<version>.zip
```

> **Important pitfall**: don't keep both an unpacked `factorio_ai_bridge/` folder and a `factorio_ai_bridge_*.zip` in
> Factorio's `mods/` folder, or an old version may be loaded (`fai doctor` warns with `mod_conflict`).

### 2.3 Configure MCP clients and the built-in always-on agent (`fai agent`)

- **MCP clients (stdio)**: `stdout` is reserved strictly for the MCP JSON-RPC protocol; logs go to `stderr` only.
  - **Claude Code**:
    ```bash
    claude mcp add factorio --env FAI_CONFIG=/abs/path/to/factorio-ai-commander/server/config.toml -- /abs/path/to/factorio-ai-commander/.venv/bin/fai-mcp
    ```
  - **Generic MCP JSON config (Claude Desktop / Cursor / Windsurf)**:
    ```json
    {
      "mcpServers": {
        "factorio": {
          "command": "/abs/path/to/factorio-ai-commander/.venv/bin/python",
          "args": ["-m", "server.interface.mcp_server"],
          "env": {
            "FAI_CONFIG": "/abs/path/to/factorio-ai-commander/server/config.toml"
          }
        }
      }
    }
    ```
- **Built-in always-on natural-language daemon (`fai agent` / `fai-agent`)**: hooks into `EventWatcher.wake` and all
  14 primitive tools of the single `ToolRegistry`, with native support for OpenAI-compatible APIs (OpenAI /
  DeepSeek / OpenRouter / Qwen / Ollama), Anthropic and Gemini:
  ```bash
  .venv/bin/fai agent [--provider auto|openai|anthropic|gemini] [--model ...] [--base-url ...] [--chat-only]
  .venv/bin/fai agent --once "Check the factory dashboard and suggest fixes for bottlenecks"
  .venv/bin/fai agent --repl
  ```

### 2.4 Acceptance checks and troubleshooting

```bash
.venv/bin/fai doctor --json             # exit code 0 = all green
.venv/bin/fai-rcon ping                 # round-trip latency test against the live game over RCON
.venv/bin/pytest tests/test_architecture_axioms.py tests/test_tool_schemas.py tests/test_tools_imports.py -v   # verify the 4 axiomatic architecture guards, the strict schemas of the 14 tools and imports of the tools/ scripts
```

---

## 3. Agent rules and global constraints (Cs)

1. **$C_1$ No damage**: never remove or overwrite player entities; enforce `human_margin >= 2` tiles; strictly avoid
   `[NO_AI]`.
2. **$C_2$ Multiplayer determinism**: all Lua-side state lives in `storage`; no `math.random` / `game.player`.
3. **$C_3$ No cheating by default and achievement protection**: `allow_cheats=false` by default; the `/fai` channel
   (`transport="fai-command"`) does not disable achievements.
4. **$C_4$ Engine physics**: a pipe network's bounding box is ≤ 320 tiles; one landing pad per planet; no
   `stone-brick` on Aquilo and heating is mandatory; no walls in Gleba defenses.
5. **$C_5$ Player sovereignty over multiple engineers**: whether to run multiple virtual engineers, how many, and their
   roles and areas (`builder` / `defender` / `logistics` / `explorer` / `custom`) **must be explicitly authorised by the
   player**. Never call `manage_engineers(action="spawn"|"configure"|"add")` on your own initiative.
6. **$C_6$ LLM context budget**: the dashboard is ≤ 500 tokens and every tool call is protected by a serialized lock;
   errors are returned as compact JSON `{"error":"..."}` (Pydantic's strict validation returns a precise correction
   hint on bad parameters).

---

## 4. All 14 domain-orthogonal primitive tools (single `ToolRegistry`)

All tool parameters are strictly validated by Pydantic with `extra="forbid"`, and dispatched on `scope` / `action` /
`goal_type` / `kind` / `stage`:

| # | Tool | Layer | Signature and core capabilities |
|---|---|---|---|
| 1 | **`world_observe`** | `L2/L3` | `world_observe(scope="dashboard", params={})` — `scope`: `"dashboard"` (≤500-token dashboard) / `"resources"` (ore patch clusters) / `"audit"` (check existing factories) / `"supply_points"` (`params={"item":...}`) / `"map_tags"` (`[AI_ZONE]` / `[NO_AI]` / `[TAP]`) / `"lane_spare"` (measured real spare lane capacity) / `"planet_status"` / `"hazard_status"` / `"surfaces"` / `"districts"` (fixed-boundary districts and external ports) / `"capability"` (current `CapabilityProfile`) |
| 2 | **`world_events`** | `L2` | `world_events(action="poll", max_events=30)` — `action`: `"poll"` (take the debounced events) / `"summary"` (peek at the pending summary only) |
| 3 | **`world_context`** | `L3` | `world_context(action, surface=None, district=None, params={})` — `action`: `"switch_surface"` (switch planet/platform) / `"list_districts"` (list buses/districts) / `"create_district"` (open a separate fixed-boundary industrial district) / `"switch_district"` (switch the current district) / `"init_bus"` (initialise the main bus) |
| 4 | **`calc_ratio`** | `L4` | `calc_ratio(product, rate, machine_tier=None, belt_tier=None, modules="none", beacons=0)` — pure ratio solver (machines per step, input rates, belt usage, 2.1 beacon `1.5/√n` effect and power draw) |
| 5 | **`plan_factory`** | `L5` | `plan_factory(goal_type="production", spec={})` — `goal_type`: `"production"` (full-chain production planning; the rate key in `spec` is `rate`, not `target_rate`) / `"research"` (lab chain) / `"nuclear"` (40/160/480 MW full nuclear chain + temperature control) / `"mall"` (four tiers of bot malls) / `"bot_cell"` (single-item blue/red chest cell) / `"quality_upcycle"` (strictly isolated quality upcycling block) / `"smelting"` (single smelting line) / `"module"` (single production module) / `"high_beacon"` (4–8 beacon sandwich array) / `"molten_foundry"` (molten metal casting) / `"power"` (power plants on every planet) |
| 6 | **`plan_logistics`** | `L6` | `plan_logistics(kind, spec={})` — read-only `SpatialRegistry` and `ExternalPort`: `kind`: `"mining"` (single-port mining supply) / `"check_mines"` (depletion check, re-mining with `repair=True`) / `"rail_direct"` (1-N-1 solid/fluid ground or elevated direct line, registers a `DeferredHook` automatically) / `"rail_station"` (RHD double-track `[L]` / `[U]` / `[Refuel]` stations with dynamic `trains_limit`) / `"rail_segment"` (RHD double-track straights / curves / T-junctions) / `"rail_dispatch"` (dispatch express trains + 2.1 low-fuel interrupts) / `"robonet"` (convex hexagonal drone network, refuses concave networks across wide seas) / `"trains_status"` / `"rail_network_status"` |
| 7 | **`plan_terrain`** | `L7` | `plan_terrain(area=[x0,y0,x1,y1], tile_item=None, build_mode=None)` — levelling on every planet (landfill on Nauvis/Gleba, `foundation` on Vulcanus/Fulgora, two-stage `ice-platform` + `concrete` on Aquilo with `stone-brick` forbidden) |
| 8 | **`plan_defense`** | `L7` | `plan_defense(action="plan", spec={})` — `action`: `"plan"` (defenses / lightning protection / freeze protection / space platforms on every planet) / `"demolisher_killbox"` (demolisher killing zone on Vulcanus) / `"status"` / `"resupply"` / `"repair"` / `"maintain"` (restock + rebuild + repair in one step) |
| 9 | **`evolve_factory`** | `L7` | `evolve_factory(action, spec={})` — ledger-driven contract transactions (power topped up first + limiters synced; never touches player buildings): `action`: `"upgrade_research"` / `"plan_upgrade"` / `"upgrade_factory"` / `"plan_modules"` / `"fill_modules"` / `"plan_beacons"` / `"add_beacons"` / `"add_gas_sink"` / `"add_meters"` |
| 10 | **`space_ops`** | `L5/L6` | `space_ops(action, spec={})` — `action`: `"plan_platform"` (ground supply station and quota production lines for 5 platform tiers; registers a `hub_ready` hook automatically) / `"launch_platform"` / `"status"` / `"set_schedule"` / `"setup_route"` (one-step interplanetary shipping setup + safety checks) / `"quotas"` / `"quota_add"` |
| 11 | **`execute_plan`** | `L8` | `execute_plan(plan_id=None, options={})` — by default advances the plan given by `plan_id` (enforces the `CapabilityProfile` Barrier and flushes `DeferredHook`s automatically); `options.action` also supports `"ghost_status"` / `"activate_trains"` / `"set_research"` / `"flush_hooks"` |
| 12 | **`bootstrap_starter`** | `L8` | `bootstrap_starter(stage="power", options={})` — standalone Phase-0 burner bootstrap from nothing (`allow_cheats=false`): `"power"` builds a burner coal loop and a steam power plant and powers it up; `"red_science"` builds labs and fully automatic red science, then hands a `DistrictLease(kind="starter")` to `WorldStore` in one step |
| 13 | **`manage_engineers`** | `L8` | `manage_engineers(action="status", spec={})` — strictly enforces C5 player sovereignty: `action`: `"status"` / `"configure"` / `"spawn"` / `"add"` / `"assign"` / `"remove"` (grouping multiple virtual engineers, with locks against task stealing) / `"control_agent"` (single character: `spawn` / `goto` / `mine` / `build` / `repair` / `follow` / `set_home` / `dismiss`, etc.) |
| 14 | **`chat_player`** | `L0/L9` | `chat_player(message)` — post a concise message in game chat with the `[AI 工程师]` prefix (2–4 lines recommended) |

---

## 5. Standard operating procedures (SOP)

### SOP 0: cold-start bootstrap from nothing (Phase-0)
When the save has no power grid or automated production yet, call directly:
- `bootstrap_starter(stage="power", options={"boilers": 4})`
- or `bootstrap_starter(stage="red_science", options={"boilers": 4, "target_rate": 0.5, "target_labs": 4})`

When it finishes, `WorldStore` automatically registers the `starter` district and the initial generating capacity,
and the main planner takes over.

### SOP 1: cold-start survey → plan → execute
1. `world_observe(scope="dashboard")` + `world_events(action="poll")` + `world_observe(scope="map_tags")` +
   `world_observe(scope="capability")`;
2. Plan the line: `plan_factory(goal_type="production", spec={"product": "logistic-science-pack", "rate": 0.5, "power": "auto"})`;
3. If the plan has many steps or involves large-scale terraforming, explain it with `chat_player` and ask the player
   to confirm;
4. Advance execution with `execute_plan(plan_id="p1", options={"max_steps": 20})` (`character` / `ghost` mode comes
   with Barrier sync protection, and registered `DeferredHook`s for activating trains / drawing platform ghosts fire
   automatically on completion);
5. When done, report the result briefly with `chat_player`.

### SOP 2: expanding across districts and evolving existing contracts
- When the main bus district nears its fixed boundary or a separate production area is needed, call
  `world_context(action="create_district", district="east_chips")` to open a non-overlapping district, never
  breaking the existing main bus;
- When a `research_finished` notice unlocks a new building tier, first check the power and limiter sync plan with
  `evolve_factory(action="plan_upgrade")`, then upgrade in place with `evolve_factory(action="upgrade_factory")`
  once confirmed;
- On attack / low ammo / freezing / lightning events, first call `world_observe(scope="hazard_status")`, then, per
  planet, `plan_defense(action="maintain")` or
  `plan_defense(action="plan", spec={"mode": "thermal"|"lightning"})`.

### SOP 3: quick rules for each planet
- **Nauvis**: `steam` / `solar` / `nuclear` by default; walls and flamethrower turrets allowed;
- **Vulcanus**: the near sea is `lava`; prefer `vulcanus_acid` power and `foundation` over lava; check
  `world_observe(scope="hazard_status")` first to avoid / clear demolisher territories
  (`plan_defense(action="demolisher_killbox")`);
- **Fulgora**: heavy lightning + oil ocean; prefer `plan_defense(action="plan", spec={"mode": "lightning"})` and
  elevated rail (`plan_logistics(kind="rail_direct", spec={"elevated": "auto", ...})`);
- **Gleba**: spoilage + spores; **defenses must not use walls** (`CapabilityProfile.allow_walls == False`); power from
  `heating_tower`;
- **Aquilo**: extreme cold, freeze protection required (`CapabilityProfile.requires_thermal_piping == True`); tiling
  is automatically two-stage `ice-platform` + `concrete` (**`stone-brick` strictly forbidden**); power from
  `heating_tower` / `fusion`.

---

## 6. Low-level RCON debugging commands

```bash
.venv/bin/fai-rcon ping
.venv/bin/fai-rcon call get_config '{}'
.venv/bin/fai-rcon call set_config '{"build_mode":"character","human_margin":3}'
.venv/bin/fai-rcon call job_status '{}'
.venv/bin/fai-rcon call deconstruct_ai '{"area":[[0,0],[32,32]],"surface":"nauvis"}'
```
