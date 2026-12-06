# Map Sync CLI and Idle Hot-Reload

`scripts/war3_maps_sync.py` is a stdlib-only operator CLI for pushing built Warcraft III 1.26a maps (from a map repository or standalone `.w3x`/`.w3m` files) to a running hostbot instance and triggering an automatic, idle-only catalog hot-reload without restarting Docker, Wine, or Star (`sudo` is not required).

## How idle hot-reload works

1. The CLI uploads only changed `.w3x`/`.w3m` files atomically to `data/maps/` (mode `0600`) and atomically updates `data/config/presets.json` (plus `supervisor.json` and `amp-settings.json` when new maps are added to or removed from `map_cycle`).
2. The CLI writes a strict, versioned request to `data/state/supervisor/reload-request.json`.
3. `ICCupSupervisor` monitors `reload-request.json`:
   - If any player is in the lobby or any match is active (`players > 0`, `active_games > 0`, or `active_matches > 0`), the supervisor records `state: "waiting_idle"` in `reload-status.json` and waits without disturbing players.
   - As soon as the instance is completely idle, the supervisor preflights every map and preset through real StormLib MPQ / W3I / AI-evidence validation **before** stopping `ghost++`.
   - If preflight fails, the supervisor writes `state: "rejected"` and keeps the current live `ghost++` running; the CLI automatically rolls back config files from `control/map-sync-backup/`.
   - If preflight passes, the supervisor performs a controlled restart of **only** the native `ghost++` process (~2–3 seconds), updates the cycle cursor cleanly, keeps Star + relay authenticated to iCCup, and writes `state: "applied"` to `reload-status.json`.
   - Once confirmed, the CLI automatically removes superseded unreferenced `.w3x` files.

## Local profile configuration

Store host-specific target settings outside the repository (default path `~/.config/war3-maps-sync/default.json`, mode `0600`):

```json
{
  "version": 1,
  "source": "/path/to/your/war3-maps",
  "ssh_host": "your-host-alias",
  "remote_dir": "/path/to/war3-dedicated",
  "bindings": {
    "example-map-slug": {
      "preset_id": "example-preset-id",
      "lobby_name_template": "Example Map v{version}"
    }
  },
  "auto_register_new": true,
  "prune_old_maps": true
}
```

For a local instance on the same machine, set `"instance_dir": "/path/to/war3-dedicated"` instead of `ssh_host`/`remote_dir`.

## Common commands

```sh
# Compare rotation against your map repository
python3 scripts/war3_maps_sync.py list

# Sync all updated and newly added maps from your map repository
python3 scripts/war3_maps_sync.py sync

# Sync and immediately open a specific preset as the next lobby
python3 scripts/war3_maps_sync.py sync --open-now <preset-id>

# Add any standalone .w3x/.w3m map (auto-creates preset, adds to rotation, reloads on idle)
python3 scripts/war3_maps_sync.py add /path/to/CustomMap.w3x --open-now

# Remove a preset from rotation and presets.json
python3 scripts/war3_maps_sync.py remove <preset-id> --delete-map

# Check live bot status and last reload receipt
python3 scripts/war3_maps_sync.py status
```
