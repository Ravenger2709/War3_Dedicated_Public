# Player message interval

In AMP, set **Lobby message interval (seconds)** under **Lobby / Messages**.
With the standalone CLI, set `lobby_message_interval` in
`data/config/amp-settings.json`. The default is 20 seconds and the allowed
range is 10–3600. Apply the setting on the next instance restart. Direct
supervisor configurations use `gameplay.lobby_message_interval`.

This one global setting controls recurring auto-start, vote-start and help hints in every lobby/match. Vote reminders follow the auto-start notice by about 3.5 seconds and help hints by about 7 seconds, so the three messages do not arrive together. Each message recomputes current human counts when sent. With auto-start disabled, vote and help hints still recur. Loaded matches receive the help hint; lobby-only start notices stop during countdown, loading and gameplay.

The vote hint shows the number of missing humans until the voting threshold is
met. Once enough are present, it tells players to type `!vote` to start.

Explicit commands answer immediately. The interval changes chat cadence only: auto-start eligibility still runs on its existing ten-second check. MOTD remains a separate join message and a custom `config/motd.txt` remains authoritative. This setting does not change empty-slot refresh frequency.
