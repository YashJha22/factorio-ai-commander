# Factorio AI Bridge

**An AI engineer teammate that plans your factory and builds it with its own character — no cheats, achievements stay on.**

This mod is the in-game half of **[Factorio AI Commander](https://github.com/saudademjj/factorio-ai-commander)**.
On its own it does nothing: it needs the companion program, which connects to your game over RCON and lets a large
language model (OpenAI, DeepSeek, Claude, Gemini, a local Ollama model and others) give the orders.

## What it does

Type something like `@ai build 0.5/s green science` in game chat, and the AI will:

1. **Read the situation** — map, resources, power grid, existing production and research progress;
2. **Plan** — ratios, site, main bus and lanes, plus any missing smelting, mining and power;
3. **Build it by hand** — its own character walks over, mines, fetches items from chests and places every entity;
4. **Keep it running** — reports progress and shortages, re-mines depleted patches, restocks and rebuilds turrets.

## Highlights

- **Three build modes**: `ghost` (blueprints for your robots), `character` (a zero-cheat virtual engineer with a real
  inventory) and `instant` (sandbox).
- **Respects players**: builds only on free ground, keeps a configurable margin from your buildings and never
  removes or changes anything you built.
- **Map tags**: `[AI_ZONE]` marks where the AI may build, `[NO_AI]` marks areas it must stay out of, and
  `[TAP:iron-plate]` shares one of your outputs so the AI reuses it.
- **Multiplayer-safe**: all state lives in `storage`; tested with real clients, including rejoining mid-build.
- **Space Age**: works on all five planets and on space platforms.
- **Achievements**: commands go through the mod's own `/fai` command, which does not disable achievements.

## Getting started

1. Install this mod and enable it.
2. Install the companion program and run `fai setup`, then `fai doctor` — see the
   [quick start](https://github.com/saudademjj/factorio-ai-commander/blob/main/README.en.md#quick-start-3-steps-in-60-seconds).
3. Host your save (Multiplayer → Host saved game) or run a dedicated server with RCON enabled.
4. Run `fai agent` and type `@ai <your order>` in chat, or connect from an MCP client such as Claude or Cursor.

In game, `/fai-status` shows the AI's state and `/fai-help` lists the map tags. Settings are under
**Settings → Mod settings → Map** and apply without a restart.

## Notes

- In multiplayer, every player needs the same mod version (the game downloads it from the portal automatically).
- Keep RCON on `127.0.0.1` or a private network; anyone who can reach RCON can run commands on your server.
- The mod name and settings are translated into English and Simplified Chinese; chat messages and command output are
  currently in Chinese only.

## Links

- Source code, documentation and issue tracker: https://github.com/saudademjj/factorio-ai-commander
- User guide: https://github.com/saudademjj/factorio-ai-commander/blob/main/docs/en/USER_GUIDE.md
- License: MIT
