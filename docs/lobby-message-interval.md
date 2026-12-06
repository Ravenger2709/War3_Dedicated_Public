# Player message interval

In AMP, set **Lobby message interval (seconds)** and **Help message interval (seconds)** under **Lobby / Messages**.
With the standalone CLI, set `lobby_message_interval` and `help_message_interval` in
`data/config/amp-settings.json`. `lobby_message_interval` defaults to 20 seconds (allowed
range 10–3600) and controls recurring auto-start and `!vote` lobby notices.
`help_message_interval` defaults to 1200 seconds (20 minutes, allowed range 10–7200)
and controls recurring `!help` hints in lobby and loaded match chat. Apply changes on
the next instance restart. Direct supervisor configurations use
`gameplay.lobby_message_interval` and `gameplay.help_message_interval`.

Vote reminders follow the auto-start notice by about 3.5 seconds so lobby messages do
not arrive together. When `!help` shares the same cadence as `lobby_message_interval`,
it follows by about 7 seconds; otherwise it runs on its own `help_message_interval`
cadence (staggered on the first lobby notice). Each message recomputes current human
counts when sent. With auto-start disabled, vote and help hints still recur. Loaded
matches receive the help hint; lobby-only start notices stop during countdown, loading
and gameplay.

The vote hint shows the number of missing humans until the voting threshold is
met. Once enough are present, it tells players to type `!vote` to start.

Explicit commands answer immediately. The interval changes chat cadence only: auto-start eligibility still runs on its existing ten-second check. MOTD remains a separate join message and a custom `config/motd.txt` remains authoritative. This setting does not change empty-slot refresh frequency.
