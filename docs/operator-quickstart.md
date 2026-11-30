# Install with AMP

You need AMP with a Docker Engine on a Linux amd64 host. The AMP control
container manages a separate War3 runtime container. Start with a trusted runtime
image, its release identity and the matching source archive. For the current
checkout, use a runtime built and accepted from that source. [Release downloads](https://github.com/Ravenger2709/War3_Dedicated_Public/releases) · [Build guide](build-from-source.md).

If you use Docker without AMP, follow the [standalone guide](standalone.md).


## Required third-party files (one-time setup)

**Official Star download:** [iCCup BETA Star Launcher](https://iccup.com/files/view/iCCup_BETA_Star_Launcher.html) ([official files page](https://iccup.com/files.html)). It is **not** the classic iCCup Launcher. Download/install or extract it in a private source location and, if necessary, use the official updater to reach the **verified Star 4.3.75.75** build. The runtime pins the exact set and SHA-256 hashes of 31 files in `config/star-vendor-files.json`; a newer official release is **not automatically compatible**. Do not disable these checks or use third-party repacks.

**There is no requirement to install Warcraft III on Ubuntu/AMP or start the game engine.** The Docker runtime already supplies GHost++, Wine, Xvfb and all open-source bot components. For the **single setup operation**, the operator needs only local, legally obtained source files:

- `--star-dir`: unpacked/updated Star directory containing `Launcher.exe` and its dependencies; this is **not** the installer download path.
- `--game-dir`: folder with `war3.exe`, `game.dll` and `War3Patch.mpq` from Warcraft III 1.26a. No other Warcraft files are read by setup. The two PE files are validated/copied as **metadata only**, never executed; the MPQ supports map checksums.
- `--map`: selected `.w3x` or `.w3m` map; `--redist`: pinned VC2015 x86 installer (or let setup find it under the supported Star paths).

These paths must be accessible **on the host executing setup**, for example in a private temporary staging directory on your Docker host, but do not need to become a full local Warcraft or Star installation. The setup command below copies only the allowlisted files to private per-instance `vendor/` and `data/` paths. Subsequent AMP Start/Stop/Restart uses those private files via Docker mounts and does not ask for the original source paths again. Keep a separate authorized backup for recovery. Do not place proprietary assets in the public Git repository, Docker image, or release assets.


## 1. Make the two images available

For a release archive, verify the checksums and load the runtime as shown in
[standalone installation](standalone.md#requirements). Keep the release identity
with the matching image. It contains the approval and image metadata checked
during setup.

If using a registry rather than the release archive, authenticate as needed and pull the supplied runtime and control digest references:

```bash
docker pull "$RUNTIME_PULL_REF"
docker pull "$CONTROL_PULL_REF"
```

Alternatively build the trusted control image from its pinned base images:

```bash
docker build --platform linux/amd64 -t war3-amp-control:local docker/amp-control
```

Set the AMP template's Docker image to the control image you built or pulled.
Keep the container policy **Required**. Mount `/var/run/docker.sock` into the
trusted control container only. That socket grants Docker administrator access.
[AMP control image](../docker/amp-control/README.md).

## 2. Create a stopped managed AMP instance

Use ADS's ordinary instance wizard with the War3 production Generic template.
API integrations must use `ADSModule/CreateInstanceFromSpec` with managed
configuration enabled: verify **ManagementMode=10**. Do not force
`AutoConfigure=false`, which creates a standalone mode 0 instance. Keep this
new instance stopped until setup and account/map configuration are complete.

The application directory must be a **new** `war3-production` directory under
that instance's host directory. If AMP already created an empty application
directory, verify its exact path and remove only that empty directory with
`rmdir`. Setup refuses every existing destination, including empty directories
and links. It never replaces another server's files.

## 3. Prepare the instance data

Run from the trusted release checkout on the Docker host as the non-root owner
of the AMP instance data. Its UID/GID must also be the runtime data owner. The
destination's parent must already exist, be owned by this user, and not be
group/world writable. Use the **host** instance path, not the control container's
`/AMP` path: it is recorded for the host Docker daemon's bind mounts.

```bash
python3 scripts/setup-production-instance.py --noninteractive \
  --release-identity /absolute/trusted/release-identity.json \
  --image "$RUNTIME_PULL_REF" \
  --instance-dir "$AMP_HOST_INSTANCE/war3-production" \
  --star-dir /absolute/licensed/Star \
  --game-dir /absolute/licensed/Warcraft-III-1.26a \
  --redist /absolute/licensed/vc_redist.x86.exe \
  --map /absolute/licensed/chosen.w3x
```

Omit `--noninteractive` to be prompted for missing paths. There are no profile,
username or password arguments. `--redist` is optional when the VC2015 x86
installer is at `Star/vc_redist.x86.exe`, `Star/redist/vc_redist.x86.exe`, or
`Star/Redist/vc_redist.x86.exe`; setup checks only these named locations.
`--image-id` is an alias for `--image`; either may select an already-local image
ID or reference. If omitted, setup uses the identity's immutable pull reference,
or its original approved ID when no pull reference was exported.

Setup verifies the source, image and platform against the release identity
before copying assets. Keep the image and checkout paired if setup reports an
identity mismatch. Maintainers with an accepted exact image ID can supply its
gate with `--gate /absolute/main-approved.json`.

Setup validates the release-approved `config/star-vendor-files.json` and copies
only its 31 named Star files. It verifies the VC2015 installer SHA-256:

```text
fdd1e1f0dcae2d0aa0720895eff33b927d13076e64464bb7c7e5843b7667cd14
```

It reads only the explicitly selected map, the named Star/redist inputs, and
`war3.exe`, `game.dll`, `War3Patch.mpq` under the provided game directory. The two
PE files go to `vendor/game` as metadata, the MPQ to `data/warcraft`, and the map
to `data/maps/selected.w3x` (`.w3m` input is also accepted). It never executes PE,
Wine or the game engine. Original bytes and permissions are left unchanged;
profiles, cached credentials and the rest of the game installation are neither
read nor copied. Source paths and ancestors must be real paths without links;
source files must be regular, single-link files.

Before publishing the new tree, setup runs only the accepted image's Python
map analyzer with the copied map mounted read-only. It uses no network,
Wine, engine, profile or account input. Limits are 30 seconds, 64 KiB output,
256 MiB memory, 32 processes and one CPU. Its whole-map SHA must match the
validated input. A timeout, failed analyzer or invalid result removes staging.

The prepared tree has directories mode 0700 and files mode 0600, owned by the
data owner. Partial failures remove only the private staging tree. Publishing
uses Linux atomic no-replace rename, so a destination created during setup also
survives untouched. Do not run setup as root or point it inside an original
Star/game installation.

## 4. Configure account and map, then Start

In **War3_Dedicated → Account**, enter the iCCup username and password. The bot
generates the private Star profile at Start. For File Manager and terminal
options, see [account settings](account-setup.md).

The File Manager root is already `war3-production`: open
`data/config/presets.json`, `vendor/profile`, and `control/account-input.json`
directly, without another `war3-production/` prefix. Keep these private files
out of Git, issue attachments, images and release artifacts.

Setup creates the first map preset and selects it automatically. In **Map
presets**, check that **Lobby rotation (preset IDs JSON)** contains that preset's
ID. Add maps later through File Manager and append their preset IDs in the order
you want to host them. [Map presets and lobby rotation](map-presets.md).

Click **Start** and open **Console**. `Lobby is ready.` confirms that the
supervisor accepted the current lobby's publication. Publish **TCP 6113** for
game traffic. Keep the relay and HTTP status ports on container loopback.
[Console and readiness](operator-logs.md).

## Maintainer: export a release identity

Run this only with the actual main-approved gate and its exact accepted local
image ID. No approval is invented from a build receipt, a tag or equivalent
image contents:

```bash
python3 scripts/export-release-identity.py \
  --gate /absolute/private/main-approved.json \
  --image-id "$EXACT_ACCEPTED_IMAGE_ID" \
  --pull-ref "$RUNTIME_PULL_REF" \
  --output /absolute/release/release-identity.json
```

The output path must be new. `--pull-ref` is optional; when supplied it must be
an immutable reference already present in the accepted image's local
`RepoDigests`. Export inspects only that local image, calls `production.gate`
with the original ID, verifies its source-digest label, and exports the complete
Config, RootFS and platform plus the unmodified gate. Distribute the resulting
JSON through the existing trusted release process. This helper does not change
GitHub publication, package visibility or CI workflows.
