#!/usr/bin/env python3
"""Propose Umbrel app updates as pull requests.

For each app (scrypted, keystone) this script:
  1. reads the image pinned in <app>/docker-compose.yml,
  2. looks up newer stable upstream releases and keeps only those that are at
     least COOLDOWN_DAYS old,
  3. opens (or refreshes) a PR on branch chore/<app>-<version> for the newest
     eligible release, closing older open chore/<app>-* PRs.

It never merges anything. Set DRY_RUN=1 to only print what it would do.
"""

import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

COOLDOWN_DAYS = int(os.environ.get("COOLDOWN_DAYS") or "4")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
NOW = datetime.now(timezone.utc)
COOLDOWN = timedelta(days=COOLDOWN_DAYS)
UA = "bordeo-umbrel-apps-update-apps"


def http(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read()
        return (json.loads(body) if body else None), resp.headers


def parse_ts(value):
    # Handles "Z", offsets and nanosecond fractions.
    value = value.strip().replace("Z", "+00:00")
    value = re.sub(r"\.(\d{6})\d+", r".\1", value)
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def gh_headers():
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def github_releases(repo):
    """Return {version: release} for stable releases."""
    releases = {}
    for page in range(1, 6):
        data, _ = http(f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}", gh_headers())
        if not data:
            break
        for rel in data:
            if rel.get("prerelease") or rel.get("draft") or not rel.get("published_at"):
                continue
            tag = (rel.get("tag_name") or "").strip().lstrip("v")
            if re.fullmatch(r"\d+\.\d+\.\d+", tag):
                releases[tag] = rel
        if len(data) < 100:
            break
    return releases


def vkey(version):
    return tuple(int(x) for x in version.split("."))


# ---------------------------------------------------------------- Scrypted

def find_scrypted():
    compose = Path("bordeo-scrypted/docker-compose.yml").read_text()
    m = re.search(r"image:\s*koush/scrypted:(?P<tag>v[\w.-]+?)@(?P<digest>sha256:[a-f0-9]+)", compose)
    if not m:
        raise SystemExit("scrypted: could not parse image pin")
    current_tag = m.group("tag")
    flavour_m = re.search(r"-(jammy|noble)-full$", current_tag)
    if not flavour_m:
        raise SystemExit(f"scrypted: unsupported tag flavour {current_tag}")
    flavour = flavour_m.group(0)
    tag_re = re.compile(rf"^v(\d+)\.(\d+)\.(\d+){re.escape(flavour)}$")
    cm = tag_re.match(current_tag)
    if not cm:
        raise SystemExit(f"scrypted: current tag does not match flavour pattern: {current_tag}")
    current = ".".join(cm.groups())

    hub = {}
    url = ("https://hub.docker.com/v2/repositories/koush/scrypted/tags"
           f"?page_size=100&ordering=-last_updated&name={flavour.lstrip('-')}")
    for _ in range(20):
        if not url:
            break
        data, _ = http(url)
        for t in data.get("results") or []:
            mm = tag_re.match(t.get("name") or "")
            if mm and t.get("digest") and t.get("last_updated"):
                hub[".".join(mm.groups())] = t
        url = data.get("next")

    releases = github_releases("koush/scrypted")
    print(f"scrypted: current {current_tag}; {len(hub)} stable {flavour} tags on Docker Hub")

    candidates = []
    for version, t in hub.items():
        if vkey(version) <= vkey(current):
            continue
        dates = [parse_ts(t["last_updated"])]
        rel = releases.get(version)
        if rel:
            dates.append(parse_ts(rel["published_at"]))
        released = max(dates)  # young if either source says it is young
        candidates.append({
            "version": version,
            "tag": t["name"],
            "digest": t["digest"],
            "released": released,
            "notes": (rel or {}).get("body") or "",
            "url": (rel or {}).get("html_url") or f"https://hub.docker.com/r/koush/scrypted/tags?name={t['name']}",
        })
    return {"app": "scrypted", "current": current, "current_tag": current_tag, "candidates": candidates}


# ---------------------------------------------------------------- Keystone

GHCR_REPO = "seearms/keystone-aio"


def ghcr_token():
    data, _ = http(f"https://ghcr.io/token?scope=repository:{GHCR_REPO}:pull")
    return data["token"]


def ghcr_tags(token):
    tags, last = [], None
    for _ in range(50):
        url = f"https://ghcr.io/v2/{GHCR_REPO}/tags/list?n=100" + (f"&last={last}" if last else "")
        data, _ = http(url, {"Authorization": f"Bearer {token}"})
        page = data.get("tags") or []
        if not page:
            break
        tags += page
        last = page[-1]
        if len(page) < 100:
            break
    return tags


ACCEPT_MANIFEST = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


def ghcr_manifest(token, ref):
    return http(f"https://ghcr.io/v2/{GHCR_REPO}/manifests/{ref}",
                {"Authorization": f"Bearer {token}", "Accept": ACCEPT_MANIFEST})


def ghcr_image_info(token, tag):
    """Return (index digest, created timestamp, labels) for a tag."""
    manifest, headers = ghcr_manifest(token, tag)
    digest = headers.get("Docker-Content-Digest")
    if "manifests" in manifest:  # multi-arch index: inspect the amd64 image
        children = [m for m in manifest["manifests"]
                    if m.get("platform", {}).get("architecture") == "amd64"]
        if not children:
            raise RuntimeError(f"no amd64 image in {tag}")
        manifest, _ = ghcr_manifest(token, children[0]["digest"])
    config, _ = http(f"https://ghcr.io/v2/{GHCR_REPO}/blobs/{manifest['config']['digest']}",
                     {"Authorization": f"Bearer {token}"})
    labels = (config.get("config") or {}).get("Labels") or {}
    created = labels.get("org.opencontainers.image.created") or config.get("created")
    return digest, created, labels


def find_keystone():
    compose = Path("bordeo-keystone/docker-compose.yml").read_text()
    m = re.search(r"image:\s*ghcr\.io/seearms/keystone-aio:(?P<tag>[\w.-]+)@(?P<digest>sha256:[a-f0-9]+)", compose)
    if not m:
        raise SystemExit("keystone: could not parse image pin")
    current = m.group("tag")
    if not re.fullmatch(r"\d+\.\d+\.\d+", current):
        raise SystemExit(f"keystone: unexpected current tag {current}")

    token = ghcr_token()
    tags = sorted((t for t in ghcr_tags(token) if re.fullmatch(r"\d+\.\d+\.\d+", t)), key=vkey)
    releases = github_releases("seeARMS/keystone")
    print(f"keystone: current {current}; stable ghcr tags: {', '.join(tags)}")

    candidates = []
    for tag in tags:
        if vkey(tag) <= vkey(current):
            continue
        digest, created, labels = ghcr_image_info(token, tag)
        source = labels.get("org.opencontainers.image.source", "")
        if source and "seearms/keystone" not in source.lower():
            print(f"keystone: {tag} has unexpected source label {source}; skipping")
            continue
        rel = releases.get(tag)
        if rel:
            released = parse_ts(rel["published_at"])
        elif created:
            released = parse_ts(created)
        else:
            print(f"keystone: {tag} has no release date; skipping")
            continue
        candidates.append({
            "version": tag,
            "tag": tag,
            "digest": digest,
            "released": released,
            "notes": (rel or {}).get("body") or "",
            "url": (rel or {}).get("html_url") or "https://github.com/seeARMS/keystone/releases",
        })
    return {"app": "keystone", "current": current, "current_tag": current, "candidates": candidates}


# ---------------------------------------------------------------- file edits

def replace_once(text, pattern, repl, what):
    new, n = re.subn(pattern, lambda _: repl, text, count=1, flags=re.M)
    if n != 1:
        raise SystemExit(f"expected to replace 1 {what}, got {n}")
    return new


def set_release_notes(text, lines):
    block = "releaseNotes: |-\n" + "".join(f"  {line}\n" if line.strip() else "\n" for line in lines)
    pattern = r"^releaseNotes:.*\n(?:(?:[ \t].*)?\n)*"
    return replace_once(text.rstrip("\n") + "\n", pattern, block, "releaseNotes block").rstrip("\n") + "\n"


def short_notes(body, limit=40):
    body = (body or "").strip().replace("\r\n", "\n")
    return [line.rstrip() for line in body.splitlines()[:limit]]


def edit_scrypted(c):
    version, tag, digest = c["version"], c["tag"], c["digest"]
    compose = Path("bordeo-scrypted/docker-compose.yml")
    compose.write_text(replace_once(
        compose.read_text(),
        r"image:\s*koush/scrypted:v[\w.-]+@sha256:[a-f0-9]+",
        f"image: koush/scrypted:{tag}@{digest}", "image pin"))

    manifest = Path("bordeo-scrypted/umbrel-app.yml")
    text = replace_once(manifest.read_text(), r'^version:\s*".*"$', f'version: "{version}"', "version field")
    if c["notes"]:
        lines = [f"Scrypted {version} ({tag}).", ""] + short_notes(c["notes"])
    else:
        lines = [f"Scrypted {version} ({tag}).", f"Image digest {digest}."]
    manifest.write_text(set_release_notes(text, lines))

    readme = Path("README.md")
    readme.write_text(re.sub(r"koush/scrypted:v[\w.-]+", f"koush/scrypted:{tag}", readme.read_text(), count=1))
    return [str(compose), str(manifest), "README.md"]


def edit_keystone(c):
    version, digest = c["version"], c["digest"]
    compose = Path("bordeo-keystone/docker-compose.yml")
    compose.write_text(replace_once(
        compose.read_text(),
        r"image:\s*ghcr\.io/seearms/keystone-aio:[\w.-]+@sha256:[a-f0-9]+",
        f"image: ghcr.io/seearms/keystone-aio:{version}@{digest}", "image pin"))

    manifest = Path("bordeo-keystone/umbrel-app.yml")
    text = replace_once(manifest.read_text(), r'^version:\s*".*"$', f'version: "{version}"', "version field")
    lines = [f"Keystone {version} (ghcr.io/seearms/keystone-aio:{version})."]
    if c["notes"]:
        lines += [""] + short_notes(c["notes"])
    manifest.write_text(set_release_notes(text, lines))
    return [str(compose), str(manifest)]


# ---------------------------------------------------------------- git / PRs

def run(*args, check=True):
    res = subprocess.run(args, text=True, capture_output=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(args)}\n{res.stderr}")
    return res


def prs_for(branch, state):
    out = run("gh", "pr", "list", "--state", state, "--head", branch, "--json", "number,state").stdout
    return json.loads(out or "[]")


def remote_branch_exists(branch):
    return run("git", "ls-remote", "--exit-code", "--heads", "origin", branch, check=False).returncode == 0


def close_older_prs(app, keep_branch):
    out = run("gh", "pr", "list", "--state", "open", "--json", "number,headRefName").stdout
    for pr in json.loads(out or "[]"):
        head = pr["headRefName"]
        if head.startswith(f"chore/{app}-") and head != keep_branch:
            print(f"{app}: closing superseded PR #{pr['number']} ({head})")
            if not DRY_RUN:
                run("gh", "pr", "close", str(pr["number"]), "--delete-branch",
                    "--comment", f"Superseded by {keep_branch}.")


def propose(info, best, edit):
    app = info["app"]
    branch = f"chore/{app}-{best['version']}"

    done = prs_for(branch, "open") + prs_for(branch, "merged")
    if done:
        states = ", ".join(f"#{p['number']} {p['state']}" for p in done)
        print(f"{app}: PR for {branch} already exists ({states}); nothing to do.")
        close_older_prs(app, branch)
        return

    exists = remote_branch_exists(branch)
    print(f"{app}: {'refreshing existing branch' if exists else 'creating branch'} {branch}")
    if DRY_RUN:
        print(f"{app}: DRY_RUN, not pushing or opening a PR")
        return

    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    run("git", "checkout", "-B", branch, "origin/main")
    files = edit(best)
    run("git", "add", *files)
    if run("git", "diff", "--cached", "--quiet", check=False).returncode == 0:
        raise RuntimeError(f"{app}: edits produced no changes")
    run("git", "commit", "-m", f"chore({app}): bump to {best['version']} ({best['tag']})")
    # The branch is rebuilt from current main, so an old leftover branch is replaced.
    run("git", "push", "--force", "origin", f"{branch}:{branch}")

    released = best["released"].strftime("%Y-%m-%d %H:%M UTC")
    notes = "\n".join(short_notes(best["notes"])) or "(no upstream release notes)"
    body = f"""## {app.capitalize()} update

- **From:** {info['current_tag']}
- **To:** {best['tag']}@{best['digest']}
- **App version:** {best['version']}
- **Upstream release date:** {released}
- **Upstream release:** {best['url']}
- **Cooldown:** {COOLDOWN_DAYS} days (a release is proposed only once it is at least this old)

### Upstream notes

~~~
{notes}
~~~

Please review the digest pin and test on Umbrel before merging. **No auto-merge.**
"""
    body_file = Path(f"/tmp/pr-body-{app}.md")
    body_file.write_text(body)
    run("gh", "pr", "create", "--base", "main", "--head", branch,
        "--title", f"chore({app}): bump to {best['version']}", "--body-file", str(body_file))
    print(f"{app}: opened PR for {branch}")
    close_older_prs(app, branch)


def main():
    apps = {"scrypted": (find_scrypted, edit_scrypted), "keystone": (find_keystone, edit_keystone)}
    selected = sys.argv[1:] or list(apps)
    failed = False
    for app in selected:
        finder, edit = apps[app]
        try:
            info = finder()
            eligible = []
            for c in sorted(info["candidates"], key=lambda c: vkey(c["version"])):
                age = (NOW - c["released"]).total_seconds() / 86400
                ok = NOW - c["released"] >= COOLDOWN
                if ok:
                    eligible.append(c)
                print(f"{app}: candidate {c['version']} released {c['released']:%Y-%m-%d %H:%M} UTC "
                      f"({age:.1f} days old) -> {'eligible' if ok else 'waiting for cooldown'}")
            if not eligible:
                print(f"{app}: no eligible update (cooldown {COOLDOWN_DAYS} days).")
                continue
            best = max(eligible, key=lambda c: vkey(c["version"]))
            print(f"{app}: selected {best['version']} ({best['tag']}@{best['digest']})")
            propose(info, best, edit)
        except Exception as exc:  # keep going with the other app, fail the job at the end
            failed = True
            print(f"{app}: ERROR {exc}", file=sys.stderr)
        finally:
            if not DRY_RUN:
                run("git", "checkout", "-f", "main", check=False)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
