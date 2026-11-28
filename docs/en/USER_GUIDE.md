# Factorio AI Commander — Player Guide and Command Reference

[简体中文](../USER_GUIDE.md) · **English**

> Turn an LLM into a **real AI engineer teammate** in *Factorio 2.1* (base game + Space Age).
> Built on a **10-layer decoupled architecture following MIT axiomatic design + a single world ledger (`WorldStore`)
> + 14 high-level primitive tools**, it understands your existing factory, listens to what you say in game chat,
> builds inside fixed-boundary districts according to your map tags, and automatically sets up mining, power plants,
> research, defenses, turret repairs and rockets to space — while **never removing anything you built and keeping
> achievements enabled by default**.

---

## 1. Pick a cooperation mode

You can switch at any time in game (**Settings → Mod settings → Map**; changes apply immediately, no restart needed):

| Mode | What it's like | When to use it |
|---|---|---|
| **`ghost` (default)** | The AI only places blueprint ghosts (with circuit wires, modules and ammo requests), and construction robots or you build them; once stations/hubs are finished, trains and platform ghosts are activated automatically | The easiest and safest option; strongly recommended in mid/late game once you have a robot network |
| **`character`** | The AI has its own virtual engineer character that really walks around the map, carries materials, fetches items from chests or hand-crafts them, fights stray biters, retreats from strong enemies and respawns at base 10 seconds after dying | When you want a "zero-cheat real teammate" for co-op early game |
| **`instant` (sandbox)** | Buildings appear instantly, boilers are fuelled automatically, trains depart right away | Creative sandbox experiments, quickly previewing layouts |

> **Achievements**: by default the tools use the mod's own `/fai` command channel (`transport = "fai-command"`),
> which **does not disable achievements**.

---

## 2. Install and start in 60 seconds

Prerequisites: **Factorio 2.1** (base game or Space Age) and **Python 3.11+**.

### Option 1: one-click setup script (recommended, easiest)

- **Windows**: double-click `scripts\setup_windows.bat` in the project
- **macOS / Linux**: in a terminal, from the project folder, run:
  ```bash
  ./scripts/setup.sh
  ```

The script detects Python, creates an isolated virtual environment `.venv`, installs dependencies, installs the mod
into your Factorio `mods/` folder and enables it, generates a random RCON password and config file, and prints an AI
(MCP) config you can paste straight in.

### Option 2: use the packaged mod zip (for manual installs or sharing with friends)

Run `fai pack-mod` to produce the mod in the official format:

```text
dist/factorio_ai_bridge_<version>.zip
```

Put it in Factorio's `mods` folder (**note**: don't also keep an unpacked folder with the same name,
`factorio_ai_bridge/` — use one or the other):

| Platform | `mods` folder |
|---|---|
| **macOS** | `~/Library/Application Support/factorio/mods` |
| **Linux** | `~/.factorio/mods` |
| **Windows (Steam / installer)** | `%APPDATA%\Factorio\mods` |
| **Windows portable** | `mods` in the game folder (e.g. `D:\game\factorio\mods`) |

Then in game, enable **"Factorio AI Bridge"** on the **Mods** screen and restart the game.

> **Multiplayer note**: until the mod is available on the official portal, **every friend playing with you** must
> put the same `factorio_ai_bridge_<version>.zip` in their own `mods` folder and enable it, or they can't join.
> The mod follows deterministic multiplayer rules and has been tested with no desyncs.

### Option 3: connect to the game and run the health check

1. **Start the game with RCON** (pick one):
   - **Simplest (host from inside the game)**: let `fai setup` enable local RCON in the game client during install
     (or run `fai setup --enable-client-rcon` yourself), then open Factorio → **Multiplayer → Host saved game**.
   - **Dedicated server (for long sessions / multiplayer)**:
     - macOS / Linux: `./scripts/start_factorio_rcon.sh ~/saves/your-save.zip 27015 34197`
     - Windows: `scripts\start_factorio_rcon.bat D:\saves\your-save.zip 27015 34197`
2. **Check the connection in one step**:
   ```bash
   .venv/bin/fai doctor                 # Windows: .venv\Scripts\fai doctor
   ```
   If everything shows `[OK]`, you're done!

### Connect your AI (two ways to give natural-language orders; use either or both)

- **Option A: an external AI client (MCP)** — good if you want to watch detailed plans in Claude / Cursor while you
  play:
  - **Claude Code**: copy the one-line `claude mcp add factorio ...` command printed by `fai setup`;
  - **Claude Desktop / Cursor**: add `--write-mcp claude-desktop` or `--write-mcp cursor` during setup to write the
    config automatically (the entry point is `python -m server.interface.mcp_server` or `.venv/bin/fai-mcp`).
  - MCP exposes just **14 focused, orthogonal primitive tools** (down 78% from the earlier 68), so the model responds
    faster, picks tools more accurately and uses far fewer tokens.
- **Option B: type `@ai <order>` in game chat (recommended — you never leave the game!)**:
  set an API key for any model provider and start the built-in always-on teammate `fai agent` (it shares the same
  14-tool registry with MCP and responds within seconds to `@ai ` chat and to attack / low-power alerts):
  ```bash
  # Example 1: DeepSeek
  DEEPSEEK_API_KEY=your-key .venv/bin/fai agent

  # Example 2: Claude (native Anthropic API)
  ANTHROPIC_API_KEY=your-key .venv/bin/fai agent

  # Example 3: OpenAI / OpenRouter / Gemini / local Ollama
  OPENAI_API_KEY=your-key .venv/bin/fai agent
  # Free local model: .venv/bin/fai agent --base-url http://localhost:11434/v1 --model qwen2.5:14b

  # Respond to @ai chat only / one-off order from the terminal / interactive chat in the terminal:
  .venv/bin/fai agent --chat-only
  .venv/bin/fai agent --once "Show me the base dashboard and bottlenecks"
  .venv/bin/fai agent --repl
  ```

---

## 3. Working with your AI teammate in game

### 1. Give orders in chat

Press Enter (or `~`) to open game chat. Start your message with **`@ai `** or **`!ai `** (note the space after it),
and the AI receives it and replies right away:

- `@ai build a 0.5/s green science line, and set up the power plant and mines too`
- `@ai first check what my base is short on, and don't touch my old factory`
- `@ai research is done — upgrade the existing lines in place`
- `@ai put a ring of walled gun and flamethrower turrets around our production`
- `@ai switch to Vulcanus, check the demolisher territories and build a metallurgic science line`
- `@ai open a new standalone district called east_chips and build a mid-tier fully automatic bot mall there`
- `@ai start 2 construction engineers to expand the east chip area, and 1 defense engineer just for restocking and repairing the north wall`
- `@ai plan a strictly isolated quality upcycling block for legendary speed module 3, and tell me the input multiplier before deciding whether to build it`

> **You decide how many virtual engineers there are**: the AI will **never** quietly add more characters behind your
> back. How many virtual engineers run, what they're called, and which area and job each one has is entirely up to
> your explicit orders.

### 2. "Draw" your plans with map tags (strongly recommended!)

Press `M` to open the map, click "Add tag", and write one of these labels in the text so the AI understands your
layout:

| Map tag | Effect | Example |
|---|---|---|
| `[AI_ZONE]` | Marks a preferred build area for the AI (64×64 by default) | `[AI_ZONE]` |
| `[AI_ZONE:WxH]` | An AI build area of a given size | `[AI_ZONE:160x96]` |
| Two tags with the same `[AI_ZONE:name]` | Two opposite corners frame any rectangle exactly | Put `[AI_ZONE:new-plant]` at the top-left and another `[AI_ZONE:new-plant]` at the bottom-right |
| `[NO_AI]` / `[NO_AI:WxH]` | Marks a no-build area; the AI's districts, mines, corridors and defenses all stay strictly out of it | `[NO_AI:100x80]` |
| `[TAP:item-name]` | Shares an output of a line you built so the AI reuses it instead of building that upstream again | On your iron plate output belt: `[TAP:iron-plate]` |

### 3. In-game settings (apply live, no restart)

Open **Settings → Mod settings → Map** to adjust at any time:

| Setting | Default | Description |
|---|---|---|
| Default build mode | `ghost` | Switch between `ghost` / `character` / `instant` at any time |
| Safety margin from player buildings (tiles) | `2` | How many tiles the AI keeps away from your buildings (the world ledger enforces ≥ 2) |
| Allow cheat agent actions | Off | Off means strictly zero cheating; turn on only for sandbox testing |
| AI character auto-resupply from chests / auto hand-craft missing items | On | In character mode, fetches missing items from nearby chests or hand-crafts small amounts |
| AI character auto-defend & flee from heavy threats | On | Fights back against stray biters; retreats from nests / demolishers / stompers |
| AI character auto-respawn delay (seconds) | `10` | Respawns at base after death and keeps its task queue (`0` turns it off) |
| AI chat prefix | `[AI 工程师]` | The name prefix the AI uses in game chat; change it to whatever you like, e.g. `[AI Engineer]` |

---

## 4. Command reference

### 1. In-game slash commands

| Command | Who can use it | What it does |
|---|---|---|
| `/fai-status` | All players | Shows the mod version, current mode, safety margin, the AI character's position and state, the number of running / blocked build tasks and pending events |
| `/fai-help` | All players | Prints quick-start commands and how to use the `[AI_ZONE]` / `[NO_AI]` / `[TAP:...]` tags in chat |
| `/fai <JSON>` | Admins / RCON only | Low-level debugging: send a JSON request straight to the mod |

### 2. Terminal CLI commands

```bash
# One-step setup / health check / mod packaging
.venv/bin/fai setup [-y] [--enable-client-rcon] [--write-mcp claude-desktop|cursor]
.venv/bin/fai doctor [--json]
.venv/bin/fai pack-mod [--out ~/Desktop]

# Start the always-on natural-language teammate (listens for @ai chat and alerts)
.venv/bin/fai agent [--chat-only] [--once "..."] [--repl]

# Start the MCP stdio server by hand (usually launched by Claude / Cursor)
.venv/bin/fai-mcp
# or: .venv/bin/python -m server.interface.mcp_server

# Low-level RCON debugging
.venv/bin/fai-rcon ping
.venv/bin/fai-rcon call job_status '{}'

# Run the full unit test suite and the 4 architecture guards
.venv/bin/pytest -q
```

---

## 5. Ready-to-use orders (prompt examples)

### Early game and basic production
- "This is a brand-new save starting from nothing. With a zero-cheat character, bootstrap from mining coal by hand all
  the way to steam power and a fully automatic red science line (`bootstrap_starter`)."
- "First look at the global dashboard and map tags, don't touch my existing buildings, and build a 0.5/s red + green
  science line inside the `[AI_ZONE]` I drew."
- "Work out how many machines and how much input 1 blue science per second needs, but don't build it yet."
- "Build a full 480 MW (2×2) nuclear chain with temperature-based fuel saving (including uranium mining, centrifuge
  enrichment, fuel cells, spent-fuel reprocessing and fuel control based on the reactor temperature limit)."

### Upgrades, speed-ups and maintenance
- "Check which AI mines are about to run dry, and automatically open new ones nearby for those that do."
- "Queue the next tier of assembler / belt / inserter research; once it's done, upgrade the whole factory in place
  and resync the limiters."
- "Add speed / productivity modules to the AI's existing lines, add beacons too, and top up power first if it's
  short."
- "Nearby ore or oil is running low — bring 15/s of copper ore (or crude oil by fluid wagon) back to the bus by train
  from within 2000 tiles, and activate the trains automatically once the wagons are built."
- "Add an excess-gas outlet to the old refinery block so full petroleum gas doesn't stall lubricant."

### Defense and clearing biters
- "Check defense status, then put a ring of gun + laser + flamethrower turrets around every AI production line, with
  double walls, gates and early-warning radar."
- "Maintain the defenses in one go: restock low turrets and upgrade them to piercing ammo, and rebuild and repair
  turrets damaged by biters."

### Space Age and space platforms
- "Build a rocket silo, then plan and launch a `science` white science space platform for me, landing the packs onto
  the bus to feed 6-pack research."
- "Switch to `fulgora`: first cover everything with lightning protection, build a lightning storage power plant, then
  use elevated rail across the shallow oil ocean to bring in scrap and build a 0.5/s electromagnetic science line."
- "Switch to `vulcanus`: check the demolisher territories, build a sulfuric acid neutralisation power plant, and set
  up a railgun killing zone outside `(300, -200)`."
- "Switch to `gleba`: build a wall-less Tesla and rocket turret defense against stompers, and a 0.5/s agricultural
  science line."
- "Switch to `aquilo`: first lay ice platform plus concrete and make sure everything is heated so nothing freezes,
  build a fusion power plant, then a cryogenic science line."
- "Using the armed cargo ship that's already built, set up an automatic interplanetary route carrying 1000
  metallurgic science packs from `vulcanus` to `nauvis` in one step."

---

## 6. FAQ and troubleshooting

1. **`fai doctor` says `rcon_tcp` can't reach `127.0.0.1:27015`**
   - Single-player games don't open RCON. You must use **Multiplayer → Host saved game** (after running
     `fai setup --enable-client-rcon` and restarting the game), or start the save with the
     `scripts/start_factorio_rcon` dedicated-server script.
2. **It reports `mod_conflict`, or the game loads an old version of the mod**
   - Check Factorio's `mods/` folder. Don't keep both a `factorio_ai_bridge/` folder and a
     `factorio_ai_bridge_*.zip` — keep one and restart the game.
3. **In `character` mode the AI is stuck / reports missing materials (`blocked`)**
   - Type `/fai-status` in chat to see whether it's short of materials. Put a chest with the needed building materials
     near the character (within 48 tiles); the AI character will fetch them and carry on building.
4. **When starting from nothing, the steam power plant and coal mine deadlock**
   - On a fresh empty-handed save, have the AI run `bootstrap_starter(stage="red_science")`, which builds a burner
     coal loop and a self-fuelling steam power plant with zero cheating. When a normal plan builds electric coal
     mines, just put a few pieces of coal into the first boiler by hand to start it.
5. **After switching to a new save, the AI still remembers the old save's bus and district coordinates**
   - State is kept in the single source of truth `WorldStore`: everything for each surface is stored in
     **`server/worlds/<surface>.world.json`** (no scattered files). Close MCP / `fai agent`, back up or delete the
     `server/worlds/` folder, and reconnect to start recording the new world from scratch.
6. **In `character` mode, I want the AI to change its respawn point or come back to me**
   - Just tell the AI "set your respawn point next to me" or "stop what you're doing and come to me". The AI uses
     `manage_engineers(action="control_agent", ...)` to run `set_home` / `stop` / `follow`.
