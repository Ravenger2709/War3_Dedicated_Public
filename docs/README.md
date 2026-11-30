# War3 Dedicated documentation

For a first installation, use the source archive and the Docker image from the same [stable release](https://github.com/Ravenger2709/War3_Dedicated_Public/releases/tag/v0.4.1). The instructions here describe the current source. If you build it yourself, follow the [build and validation guide](build-from-source.md) to produce a matching image and release identity.

## Installation and daily use

- [Standalone Docker](standalone.md) covers installation, account entry, start, stop and backups without AMP.
- [AMP installation](operator-quickstart.md) covers the managed instance and its Docker images.
- [Account settings](account-setup.md) covers saving a Star login and changing accounts.
- [Map presets](map-presets.md) covers map discovery, rotation, computers, auto-start and vote settings.
- [Empty lobby rotation](empty-lobby-rotation.md), [player message interval](lobby-message-interval.md) and [kick voting](kick-voting.md) explain the settings and player-facing behavior.
- [Operator logs](operator-logs.md) explains the console, readiness and Analytics.
- [Host reboot recovery](host-reboot-recovery.md) explains how to restart after a reboot and when launch is blocked pending recovery.

## Development and troubleshooting

- [Build and validation](build-from-source.md) and [production image packaging](../docker/production/README.md) cover reproducible inputs and release checks.
- [Runtime contracts](contracts/) describe the native host, relay, Star and rotation protocols. The filenames use the project names in effect when the contracts were written.
- [Catalog startup](catalog-startup-integration.md), [map load limits](native-map-load-limits.md) and [input snapshots](preload-input-snapshots.md) describe how the runtime verifies maps and memory capacity.
- [Monitoring](cycle-monitoring-contract.md), [match telemetry](native-match-telemetry.md) and [chat status](native-cycle-chat-status.md) describe machine and player-facing status.
- [Star lobby lifecycle](star-lobby-lifecycle.md), [AMP reattachment](amp-runtime-reattachment.md) and [rotation recovery](cycle-recovery-writer-scope.md) describe ownership and recovery.

## Test records and research

These records describe specific builds and environments. Use them to trace past decisions and tests.

- [Runtime evidence](acceptance-evidence.md), [release validation](release-candidate-validation.md) and [rotation test checklist](phase4-acceptance-status.md).
- [AMP template comparison](amp-template-compatibility.md), [lobby selection prototype](native-next-preset-prototype.md) and [initial supervisor integration](python-cycle-supervisor-glue.md).
