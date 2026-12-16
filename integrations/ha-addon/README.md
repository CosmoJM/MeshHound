# MeshHound Home Assistant add-on (template)

This folder holds what a Home Assistant add-on for MeshHound needs:

| File | What it is |
|---|---|
| `config.yaml` | Name, version, architectures (aarch64, amd64, armv7), the web port 8787, USB serial access (`uart`, `usb`), and one option, `log_level`. |
| `build.yaml` | The image each architecture builds from: the released `ghcr.io/cosmojm/meshhound` at the same version. |
| `Dockerfile` | Adds `run.sh` to that image. |
| `run.sh` | Starts MeshHound with its data in `/data`, the add-on's own persistent folder. |
| `DOCS.md` | The help page Home Assistant shows on the add-on's **Documentation** tab. |

## Why it is a template

Home Assistant installs add-ons from an **add-on repository**: a Git repository with a `repository.yaml` at the top and
one folder per add-on. A real MeshHound add-on belongs in its own repository like that, so it can be released on its
own schedule. This folder is kept here so it is tested together with the code (`tests/test_integrations.py` checks
that its version, port and image match MeshHound's).

## Making a repository from it

1. Create a new Git repository (for example `meshhound-ha-addons`).
2. Add `repository.yaml` at the top:
   ```yaml
   name: MeshHound add-ons
   url: https://github.com/<you>/meshhound-ha-addons
   maintainer: <your name or handle>
   ```
3. Copy this folder into it as `meshhound/`, so you have `meshhound/config.yaml`, `meshhound/Dockerfile` and so on.
   Add an `icon.png` and `logo.png` there if you like (`assets/brand/icon-512.png` works for both).
4. In Home Assistant: **Settings → Add-ons → Add-on Store → ⋮ → Repositories**, add the repository's URL, then install
   **MeshHound**.

For each MeshHound release, change `version` in `config.yaml` and the three tags in `build.yaml` together.

## Trying it without a repository

Copy this folder to `/addons/meshhound/` on the Home Assistant machine (the **Samba share** or **Advanced SSH &
Web Terminal** add-on can reach `/addons`). In the Add-on Store press **⋮ → Check for updates**; MeshHound then
shows under **Local add-ons**. Home Assistant builds it on the machine, which takes a few minutes.
