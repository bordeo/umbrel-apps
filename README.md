# Bordeo Umbrel Community App Store

Community app store for [umbrelOS](https://umbrel.com) (`id: bordeo`).

## Add this store in Umbrel

1. Open **App Store**
2. Click **⋯** (three dots)
3. Choose **Community App Stores**
4. Paste the store URL:

   `https://github.com/bordeo/umbrel-apps`

5. Install apps from the **Bordeo** section

## Apps

### `bordeo-scrypted` — Scrypted

High-performance NVR / HomeKit video bridge ([Scrypted](https://www.scrypted.app/)).

| | |
|---|---|
| Image | `koush/scrypted:v0.151.0-noble-full` (pinned by tag **and** sha256 digest) |
| Flavour | `-noble-full` (current upstream `full` / `latest`; replaces older `-jammy-full`) |
| Host HTTP | `11080` (`SCRYPTED_INSECURE_PORT`) |
| Host HTTPS | `10443` (`SCRYPTED_SECURE_PORT`) |
| Umbrel Open / app_proxy | `21080` → `$GATEWAY_IP:11080` |
| Data volume | `${APP_DATA_DIR}/data/scrypted` → `/server/volume` |

**Host networking:** required for HomeKit mDNS and pairing. The HomeKit plugin keeps its default **Ciao** advertiser. Do **not** stop host avahi and do **not** set `SCRYPTED_DOCKER_AVAHI`.

**Updates:** Watchtower / Docker socket are not used. Bump image tags via PRs (see automation below) and update through Umbrel.

### Migrate from `denny-scrypted`

Documentation only — run these on your Umbrel host (SSH), not from this repo.

1. **Stop** the old app in the Umbrel UI (`denny-scrypted`).
2. **Copy** the data directory (same volume layout):

   ```bash
   # Adjust UMBREL_ROOT if your install path differs
   UMBREL_ROOT="${UMBREL_ROOT:-$HOME/umbrel}"
   mkdir -p "$UMBREL_ROOT/app-data/bordeo-scrypted/data"
   cp -a "$UMBREL_ROOT/app-data/denny-scrypted/data/scrypted" \
         "$UMBREL_ROOT/app-data/bordeo-scrypted/data/scrypted"
   ```

3. Add this community store (if needed), then **install** `bordeo-scrypted`.
4. Confirm cameras / HomeKit look correct, then **uninstall** `denny-scrypted`.

Do not run both apps at once — both bind host ports `11080` / `10443`.

### `bordeo-keystone` — Keystone

[Keystone](https://keystone.armstr.ng/) provides a virtual AI Key for UniFi
Protect. This package uses the upstream CPU image with bundled PostgreSQL
on amd64 and arm64. For hardware requirements, see
[Keystone's sizing guide](https://keystone.armstr.ng/docs/hardware/sizing/).

1. Install **Keystone** from the Bordeo community store.
2. On the Umbrel host, create
   `<umbrel-data-root>/app-data/bordeo-keystone/data/keystone.env`
   with the following line. Use your Protect console's LAN IPv4 address in
   place of the example value. The Umbrel data root is often `~/umbrel`.

   ```dotenv
   KEYSTONE_CONTROLLER_HOST=192.168.1.10
   ```

3. Stop and start Keystone from its Umbrel app menu to load the file.
4. In **UniFi Protect → UniFi Devices**, adopt the **AI Key** shown at your
   Umbrel's LAN IP. Enable **Basic Understanding** under
   **Settings → Intelligence**. The first run downloads models.
   [Keystone's after-adoption guide](https://keystone.armstr.ng/docs/after-adoption/)
   explains how to enable additional features.

Keystone uses host networking for Protect discovery (UDP 10001), AI Key
adoption (TCP 8080), and Find Anything (TCP 5432). These ports must be free.
The optional virtual AI Port is off by default and requires TCP 443, which
may already be occupied on your Umbrel. See the
[upstream port reference](https://keystone.armstr.ng/docs/networking/ports-and-vlans/).

The **Open** button uses Umbrel authentication on port 28088. The dashboard
listens on port 18088 on Umbrel's internal Docker gateway. Database files,
adoption state, and the generated `config.yaml` live in the app's `data`
directory. Configure optional features in `config.yaml`, then stop and start
the app.

## Automation

### Lint CI (`.github/workflows/lint.yml`)

On pull requests and pushes: YAML syntax check + `docker compose config` with dummy Umbrel env vars.

### App update checker (`.github/workflows/update-apps.yml`)

Runs **weekly** (Monday ~06:17 UTC) and on **workflow_dispatch**. The script `.github/scripts/update_apps.py` checks two apps:

- **Scrypted**: newer stable `koush/scrypted` images of the same flavour (e.g. `-noble-full`) on Docker Hub, cross-checked with GitHub releases on `koush/scrypted`.
- **Keystone**: newer stable `X.Y.Z` tags of `ghcr.io/seearms/keystone-aio` (no `-intel`/`-cuda`, no pre-releases), pinned by the index digest. The release date is the GitHub release `published_at` on `seeARMS/keystone`, or the image creation time if there is no release.

**4-day cooldown (configurable):** a release is only proposed once it has been published for at least **4 days**. Newer builds younger than the cooldown are ignored until they age. If several qualify, the newest eligible one is chosen. Override with the `cooldown_days` workflow input (default `4`).

When at least one update qualifies, the workflow puts all eligible updates together on one branch, `chore/weekly-app-updates`, rebuilt from `main` on every run, and opens (or refreshes) a single PR (using `GITHUB_TOKEN` only: `contents: write`, `pull-requests: write`). For each app the PR:

- bumps the image tag **and** sha256 digest in the app's `docker-compose.yml`
- bumps `version` and refreshes `releaseNotes` in the app's `umbrel-app.yml`
- writes a changelog into `releaseNotes`, covering every version between the current pin and the new one, with a link to the source:
  - **Scrypted** publishes no curated server changelog, so it is built from the `koush/scrypted` commit messages between the two releases (release commits are identified by the `gitHead` of each `@scrypted/server` npm release), grouped by version, without release-bump and housekeeping commits, plus a compare link.
  - **Keystone** uses the original release notes from the `seeARMS/keystone` GitHub releases, shortened per release if several versions are included, plus a link to the release or compare page.

  `python3 .github/scripts/update_apps.py --notes <scrypted|keystone> <from> <to>` prints the changelog for a version range without changing anything.

Older open per-app update PRs (`chore/scrypted-*`, `chore/keystone-*`) are closed and their branches deleted.

**Auto-merge:** PRs opened with `GITHUB_TOKEN` do not trigger other workflows, so the same job then runs the checks from `lint.yml` (yamllint and `docker compose config` for both apps) on the update branch. If they all pass, it squash-merges the PR and deletes the branch (`gh pr merge --squash --delete-branch`). If any check fails, the PR stays open for review and the workflow run fails.

## Layout

```
umbrel-app-store.yml          # store id + name
bordeo-scrypted/
  umbrel-app.yml              # app manifest
  docker-compose.yml          # services
  data/.gitkeep
.github/workflows/
  lint.yml
  update-apps.yml
.github/scripts/
  update_apps.py
```

Follows the [Umbrel community app store template](https://github.com/getumbrel/umbrel-community-app-store).
