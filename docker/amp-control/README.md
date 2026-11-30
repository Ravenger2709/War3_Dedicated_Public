# Optional AMP control image

This source image extends the official pinned CubeCoders `ampbase:debian` image with a pinned Docker CLI and a small supplemental-group-aware `gosu` wrapper. It runs **AMP itself** and controls a separate accepted War3 runtime container on the same host daemon. The runtime does not receive the Docker socket. The official AMP startup entrypoint is preserved.

**Security:** mounting `/var/run/docker.sock` into the trusted AMP control container grants Docker-daemon authority, effectively host-root privileges. Use only with an AMP installation and operator account you trust. Do not expose this control image to untrusted users or claim Docker's read-only mount restricts API powers.

Build from the repository root:

```bash
docker build --platform linux/amd64 -t war3-amp-control:local docker/amp-control
```

Set the Docker image in `amp/war3-production.kvp` to your built or trusted
control image tag before import. Prepare the matching War3 runtime, release
identity and instance data separately. [Install with AMP](../../docs/operator-quickstart.md).

Sources and credits: [CubeCoders dockerfiles](https://github.com/CubeCoders/dockerfiles), [Docker CLI](https://github.com/docker-library/docker), [AMPTemplates](https://github.com/CubeCoders/AMPTemplates).
