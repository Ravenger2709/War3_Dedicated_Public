# War3 Dedicated

[Русский](#по-русски) · [Documentation](docs/README.md) · [Third-party credits](ATTRIBUTION.md) · [Security](SECURITY.md)

Host Warcraft III: The Frozen Throne **1.26a** custom games on iCCup from a Linux amd64 Docker host. GHost++ serves the game, and Star Launcher signs in under Wine. Use Docker directly or manage the instance with AMP.

## Start here

For a ready-to-load image, download the runtime archive, release identity, checksums and source archive from the same [stable release](https://github.com/Ravenger2709/War3_Dedicated_Public/releases/tag/v0.4.1). Use the instructions in that release's source archive.

| I want to… | Guide |
| --- | --- |
| Run on a Docker host | [Standalone installation](docs/standalone.md) |
| Manage the bot with AMP | [AMP installation](docs/operator-quickstart.md) |
| Set up an iCCup account | [Account settings](docs/account-setup.md) |
| Add a map or change lobby settings | [Map presets and rotation](docs/map-presets.md) |
| Sync maps & hot-reload via CLI | [Map sync CLI and idle hot-reload](docs/map-sync-cli.md) |
| Build the current source | [Build and validation guide](docs/build-from-source.md) |

The project provides the hostbot and container tooling. Bring your own Star installation, licensed Warcraft III files, a map and an iCCup account. Docker supplies Wine, Xvfb and GHost++. The Warcraft III game itself runs on the players' computers.

| Setup option | Required files |
| --- | --- |
| `--star-dir` | An extracted **Star 4.3.77.77** installation containing `Launcher.exe`. Use the [official iCCup BETA Star Launcher](https://iccup.com/files/view/iCCup_BETA_Star_Launcher.html). |
| `--game-dir` | `war3.exe`, `game.dll` and `War3Patch.mpq` from Warcraft III 1.26a. |
| `--map` | A `.w3x` or `.w3m` map you can host. |
| `--redist` | The pinned VC2015 x86 installer. Setup can find it in [supported Star directories](docs/operator-quickstart.md#3-prepare-the-instance-data). |

Setup checks [the required Star files](config/star-vendor-files.json) and copies the inputs into private instance storage. Keep that directory and the original licensed files backed up. Enter the account through the interactive CLI or the private AMP fields.

The runtime publishes game traffic on **TCP 6113**. The Star relay and status HTTP service stay inside the container. SQLite stores state locally.

## Current source

The current source can host maps in an ordered rotation and run up to five loading or active matches through one native host. The next lobby opens as capacity allows. Per-map presets control auto-start, voting and computer difficulty. An empty lobby can advance on a timer while existing matches continue. [Configure presets and rotation](docs/map-presets.md).

Use a matching accepted runtime and its release identity for deployment. The stable v0.4.1 image is paired with its own checkout. [Build and validation guide](docs/build-from-source.md).

## Provenance and rights

The native host is based on [GHost++](https://github.com/ghostBot/ghostplusplus), originally by **Trevor Hogan**. Compatibility and gameplay changes are distributed as a patch against a pinned upstream revision. See [third-party credits](ATTRIBUTION.md) and [native component notices](src/hostbot/NOTICE.md).

The integration code uses the [Apache License 2.0](LICENSE). Upstream dependencies retain their own licenses. War3 Dedicated is independent of Blizzard Entertainment, iCCup and CubeCoders.

## По-русски

Для запуска на Linux amd64 нужен Docker. AMP можно подключить для управления. Возьмите образ, исходники и `release-identity.json` из одного стабильного выпуска. Подготовьте свои файлы Star 4.3.77.77 и Warcraft III 1.26a, карту и отдельный аккаунт iCCup. [Стабильный выпуск](https://github.com/Ravenger2709/War3_Dedicated_Public/releases/tag/v0.4.1) · [Установка без AMP](docs/standalone.md) · [Установка в AMP](docs/operator-quickstart.md).

Порядок карт, автостарт, голосование и компьютеры задаются в пресетах. [Настройка карт](docs/map-presets.md) · [CLI синхронизации карт и горячей перезагрузки](docs/map-sync-cli.md).
