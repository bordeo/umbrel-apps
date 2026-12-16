#!/usr/bin/env python3
"""Propose Umbrel app updates as pull requests.

  1. for each app (scrypted, keystone), reads the image pinned in
     <app>/docker-compose.yml and looks up newer stable upstream releases,
  2. keeps only releases that are at least COOLDOWN_DAYS old,
  3. puts the newest eligible release of every app together on one branch,
     chore/weekly-app-updates (rebuilt from main), and opens or refreshes a
     single PR,
  4. closes older per-app update PRs (chore/scrypted-*, chore/keystone-*).

The workflow then runs the lint checks on that branch and squash-merges the PR
only if they pass. Set DRY_RUN=1 to only print what it would do.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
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
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read()
                return (json.loads(body) if body else None), resp.headers
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
        except urllib.error.URLError:
            if attempt == 2:
                raise
        time.sleep(3 * (attempt + 1))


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
    for c in candidates:
        c["from_version"] = current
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
    for c in candidates:
        c["from_version"] = current
    return {"app": "keystone", "current": current, "current_tag": current, "candidates": candidates}


# ---------------------------------------------------------------- changelog

MAX_NOTE_LINES = 30


def npm_git_heads():
    """{version: git commit} for @scrypted/server releases on npm."""
    data, _ = http("https://registry.npmjs.org/@scrypted/server")
    return {v: x["gitHead"] for v, x in (data.get("versions") or {}).items() if x.get("gitHead")}


SCRYPTED_NOISE = re.compile(
    r"^(merge\b|postbeta$|postrelease$|publish\b|publush\b|package lock\b|verup$)"
    r"|^(core|plugins?|server): publish\b"
    r"|\bpublish pending\b"
    r"|^vendor:"
    r"|\btidy$"
    r"|^server: (bump|require) (@scrypted/)?core\b",
    re.I,
)


def clean_commit_subject(subject):
    s = subject.strip()
    s = re.sub(r"\s*https?://\S+", "", s)
    s = re.sub(r"\s*\(#(\d+)\)", r" (#\1)", s)
    return s


CONSOLE_BULLET = ("Server: plugin consoles now use authenticated RPC instead of "
                  "unauthenticated sockets (read, write, teardown and backlog fixes)")


def readable_subject(subject):
    """'webrtc: fix hksv3 crash' -> 'WebRTC: fix HKSV3 crash'."""
    s = clean_commit_subject(subject)
    names = {"webrtc": "WebRTC", "homekit": "HomeKit", "onvif": "ONVIF", "server": "Server",
             "reolink": "Reolink", "core": "Core", "hikvision": "Hikvision", "ring": "Ring",
             "google-home": "Google Home", "unifi-protect": "UniFi Protect", "sdk": "SDK"}
    m = re.match(r"^([a-z0-9-]+):\s*(.*)$", s)
    if m and m.group(1) in names:
        s = f"{names[m.group(1)]}: {m.group(2)}"
    for a, b in (("hksv3", "HKSV3"), ("hksv", "HKSV"), ("rtp", "RTP"), ("rtsp", "RTSP")):
        s = re.sub(rf"\b{a}\b", b, s, flags=re.I)
    return s


def scrypted_changelog(from_version, to_version):
    """Changelog lines for Scrypted from_version -> to_version, from upstream commits.

    Scrypted publishes no curated changelog for the server (GitHub releases only
    exist for some versions and mostly list raw commits), so this groups the
    koush/scrypted commit subjects between the two releases by the @scrypted/server
    version they shipped in, dropping release-bump and housekeeping commits.
    """
    heads = npm_git_heads()
    if from_version not in heads or to_version not in heads:
        raise RuntimeError(f"no npm gitHead for {from_version} or {to_version}")
    base, head = heads[from_version], heads[to_version]
    commits = []
    for page in range(1, 5):
        data, _ = http(
            f"https://api.github.com/repos/koush/scrypted/compare/{base}...{head}?per_page=250&page={page}",
            gh_headers())
        commits += data.get("commits") or []
        if len(data.get("commits") or []) < 250:
            break

    versions = sorted((v for v in heads if re.fullmatch(r"\d+\.\d+\.\d+", v)), key=vkey)
    between = [v for v in versions if vkey(from_version) < vkey(v) <= vkey(to_version)]
    index = {c["sha"]: i for i, c in enumerate(commits)}
    groups = {v: [] for v in between}
    for c in commits:
        subject = c["commit"]["message"].splitlines()[0] if c["commit"]["message"] else ""
        if len(c.get("parents") or []) > 1 or SCRYPTED_NOISE.search(subject.strip()):
            continue
        # The release a commit shipped in: the first version whose release commit
        # is this commit or comes after it.
        target = None
        for v in between:
            if heads[v] == c["sha"] or (heads[v] in index and index[heads[v]] > index[c["sha"]]):
                target = v
                break
        if target is None:
            target = to_version
        line = readable_subject(subject)
        bucket = groups.setdefault(target, [])
        if line.lower().startswith("server:") and "console" in line.lower():
            if CONSOLE_BULLET not in bucket:
                bucket.append(CONSOLE_BULLET)
            continue
        if line and line not in bucket:
            bucket.append(line)

    lines = [f"Scrypted {to_version}: changes since {from_version}", ""]
    bump_only = []
    for v in between:
        if groups.get(v):
            lines.append(f"{v}:")
            lines += [f"- {item}" for item in groups[v]]
            lines.append("")
        else:
            bump_only.append(v)
    if bump_only:
        lines.append(f"{', '.join(bump_only)}: version bump only, no additional changes.")
        lines.append("")
    lines.append(f"Source: https://github.com/koush/scrypted/compare/{base[:12]}...{head[:12]}")
    return trim_notes(lines)


def keystone_release_lines(body):
    """Turn a Keystone release body into concise lines: headings, bullets and short paragraphs."""
    out = []
    body = (body or "").replace("\r\n", "\n")
    # Drop the trailing boilerplate (image list, donation line).
    body = re.split(r"\nImages for amd64 and arm64:", body)[0]
    for raw in body.splitlines():
        line = raw.rstrip()
        if not line.strip():
            if out and out[-1] != "":
                out.append("")
            continue
        if line.startswith("#"):
            title = line.lstrip("#").strip()
            if out and out[-1] != "":
                out.append("")
            out.append(f"{title}:")
            continue
        line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)  # links -> text
        if line.lstrip().startswith(("- ", "* ")):
            out.append("- " + line.lstrip()[2:])
        else:
            out.append(line.strip())
    while out and out[-1] == "":
        out.pop()
    return out


def shorten(text, limit=220):
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("; "))
    if end > 80:
        return cut[: end + 1]
    return cut[: cut.rfind(" ")] + "..."


def compress_keystone(lines, budget):
    """Shorten a Keystone release to fit budget lines, keeping its structure.

    Pass 1: drop paragraphs that sit under a heading followed by bullets.
    Pass 2: shorten long lines.
    Pass 3: keep the summary paragraph and headings, drop the rest.
    """
    lines = [l for l in lines if l != ""]

    def is_heading(l):
        return l.endswith(":") and not l.startswith("-")

    # Pass 1
    out = []
    for i, line in enumerate(lines):
        if not line.startswith("- ") and not is_heading(line):
            # paragraph: drop if the enclosing section has bullets
            j = i + 1
            has_bullets = False
            while j < len(lines) and not is_heading(lines[j]):
                if lines[j].startswith("- "):
                    has_bullets = True
                j += 1
            k = i - 1
            while k >= 0 and not is_heading(lines[k]):
                if lines[k].startswith("- "):
                    has_bullets = True
                k -= 1
            if has_bullets and i > 0:
                continue
        out.append(line)
    if len(out) <= budget:
        return out

    # Pass 2
    out = [l if len(l) <= 200 else shorten(l, 200) for l in out]
    if len(out) <= budget:
        return out

    # Pass 3
    compact = []
    for i, line in enumerate(out):
        if i == 0 and not line.startswith("- "):
            compact.append(shorten(line, 200))
        elif is_heading(line):
            compact.append(line)
        elif line.startswith("- "):
            m = re.match(r"- \*\*(.+?)\*\*", line)
            if m:
                compact.append("- " + m.group(1).rstrip(":"))
    return compact[:budget]


def keystone_summary(lines, max_titles=6):
    """One or two lines for a release: its summary sentence plus section/bullet titles."""
    body = [l for l in lines if l != ""]
    if not body:
        return ["(no release notes)"]
    titles = []
    for l in body[1:]:
        if l.endswith(":") and not l.startswith("-"):
            titles.append(l[:-1])
        else:
            m = re.match(r"- \*\*(.+?)\*\*", l)
            if m:
                titles.append(m.group(1).rstrip(":"))
    if body[0].endswith(":") and not body[0].startswith("-"):
        # Release starts with section headings: use the headings as the summary.
        heads = [body[0][:-1]] + titles
        return [shorten(", ".join(dict.fromkeys(heads)), 260) + "."]
    out = [shorten(body[0], 260)]
    if titles:
        out.append("Includes: " + shorten(", ".join(dict.fromkeys(titles)), 220) + ".")
    return out


def keystone_changelog(from_version, to_version):
    releases = github_releases("seeARMS/keystone")
    between = sorted((v for v in releases if vkey(from_version) < vkey(v) <= vkey(to_version)), key=vkey)
    sections = {v: keystone_release_lines(releases[v].get("body")) for v in between}
    source = ([f"Source: https://github.com/seeARMS/keystone/releases/tag/v{between[0]}"] if len(between) == 1
              else [f"Source: https://github.com/seeARMS/keystone/compare/v{from_version}...v{to_version}",
                    "All releases: https://github.com/seeARMS/keystone/releases"])
    lines = [f"Keystone {to_version}: changes since {from_version}", ""]

    full = list(lines)
    for v in between:
        full += [f"{v}:"] + sections[v] + [""]
    if len(between) == 1 and len(full) + len(source) <= MAX_NOTE_LINES + 4:
        # A single release that fits: keep the original notes (without blank lines).
        lines = full
    elif len(full) + len(source) <= MAX_NOTE_LINES:
        lines = full
    else:
        for v in between:
            lines += [f"{v}:"] + keystone_summary(sections[v]) + [""]
    while lines and lines[-1] == "":
        lines.pop()
    return trim_notes(lines + [""] + source)


def trim_notes(lines, limit=MAX_NOTE_LINES):
    if len(lines) <= limit:
        return lines
    source = [l for l in lines if l.startswith(("Source:", "All releases:"))]
    kept = lines[: limit - len(source) - 1]
    while kept and kept[-1] == "":
        kept.pop()
    return kept + ["- (more changes in the source link)"] + source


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


def changelog_for(app, c):
    """Changelog lines for a candidate; falls back to the upstream release body."""
    try:
        if app == "scrypted":
            lines = scrypted_changelog(c["from_version"], c["version"])
        else:
            lines = keystone_changelog(c["from_version"], c["version"])
        if len(lines) > 3:
            return lines
    except Exception as exc:
        print(f"{app}: changelog lookup failed ({exc}); using upstream release notes")
    lines = [f"{app.capitalize()} {c['version']}."]
    if c.get("notes"):
        body = keystone_release_lines(c["notes"]) if app == "keystone" else short_notes(c["notes"], 24)
        lines += [""] + body
    if c.get("url"):
        lines += ["", f"Source: {c['url']}"]
    return lines


def edit_scrypted(c):
    version, tag, digest = c["version"], c["tag"], c["digest"]
    compose = Path("bordeo-scrypted/docker-compose.yml")
    compose.write_text(replace_once(
        compose.read_text(),
        r"image:\s*koush/scrypted:v[\w.-]+@sha256:[a-f0-9]+",
        f"image: koush/scrypted:{tag}@{digest}", "image pin"))

    manifest = Path("bordeo-scrypted/umbrel-app.yml")
    text = replace_once(manifest.read_text(), r'^version:\s*".*"$', f'version: "{version}"', "version field")
    manifest.write_text(set_release_notes(text, c["changelog"]))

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
    manifest.write_text(set_release_notes(text, c["changelog"]))
    return [str(compose), str(manifest)]


# ---------------------------------------------------------------- git / PRs

BRANCH = "chore/weekly-app-updates"


def run(*args, check=True):
    res = subprocess.run(args, text=True, capture_output=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(args)}\n{res.stderr}")
    return res


def write_output(name, value):
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")


def open_prs():
    out = run("gh", "pr", "list", "--state", "open", "--json", "number,headRefName").stdout
    return json.loads(out or "[]")


def remote_branch_exists(branch):
    return run("git", "ls-remote", "--exit-code", "--heads", "origin", branch, check=False).returncode == 0


def close_per_app_prs():
    """Close leftover per-app update PRs (the old one-PR-per-app layout)."""
    for pr in open_prs():
        head = pr["headRefName"]
        if head.startswith("chore/scrypted-") or head.startswith("chore/keystone-"):
            print(f"closing superseded per-app PR #{pr['number']} ({head})")
            if not DRY_RUN:
                run("gh", "pr", "close", str(pr["number"]), "--delete-branch",
                    "--comment", f"Superseded by the combined weekly update PR ({BRANCH}).")


def summary(info, best):
    return f"{info['app'].capitalize()} {info['current']} -> {best['version']}"


def propose(updates):
    title = "chore: weekly app updates (" + ", ".join(
        f"{info['app']} {best['version']}" for info, best, _ in updates) + ")"

    if DRY_RUN:
        print(f"DRY_RUN: would push {BRANCH} and open PR: {title}")
        return

    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    run("git", "checkout", "-B", BRANCH, "origin/main")

    files = []
    for info, best, edit in updates:
        files += edit(best)
    run("git", "add", *sorted(set(files)))
    if run("git", "diff", "--cached", "--quiet", check=False).returncode == 0:
        raise RuntimeError("edits produced no changes")
    run("git", "commit", "-m", title)
    # Rebuilt from current main on every run.
    run("git", "push", "--force", "origin", f"{BRANCH}:{BRANCH}")

    sections = []
    for info, best, _ in updates:
        released = best["released"].strftime("%Y-%m-%d %H:%M UTC")
        notes = "\n".join(best["changelog"])
        sections.append(f"""### {info['app'].capitalize()}

- **From:** {info['current_tag']}
- **To:** {best['tag']}@{best['digest']}
- **App version:** {best['version']}
- **Upstream release date:** {released}
- **Upstream release:** {best['url']}

~~~
{notes}
~~~
""")
    body = f"""## Weekly app updates

Only upstream releases at least {COOLDOWN_DAYS} days old are included.

""" + "\n".join(sections) + """
The workflow runs the lint and compose checks on this branch and squash-merges it if they pass. If a check fails, the PR stays open for review.
"""
    body_file = Path("/tmp/pr-body-weekly.md")
    body_file.write_text(body)

    existing = [pr for pr in open_prs() if pr["headRefName"] == BRANCH]
    if existing:
        number = existing[0]["number"]
        run("gh", "pr", "edit", str(number), "--title", title, "--body-file", str(body_file))
        print(f"refreshed open PR #{number} ({BRANCH})")
    else:
        run("gh", "pr", "create", "--base", "main", "--head", BRANCH,
            "--title", title, "--body-file", str(body_file))
        number = json.loads(run("gh", "pr", "view", BRANCH, "--json", "number").stdout)["number"]
        print(f"opened PR #{number} ({BRANCH})")
    write_output("pr_number", number)


def notes_only(args):
    """--notes APP FROM TO: print the changelog that would be written."""
    app, from_version, to_version = args
    lines = scrypted_changelog(from_version, to_version) if app == "scrypted" else keystone_changelog(from_version, to_version)
    print("\n".join(lines))
    return 0


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "--notes":
        return notes_only(sys.argv[2:])
    apps = {"scrypted": (find_scrypted, edit_scrypted), "keystone": (find_keystone, edit_keystone)}
    selected = sys.argv[1:] or list(apps)
    failed = False
    updates = []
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
            best["changelog"] = changelog_for(app, best)
            print(f"{app}: release notes:\n" + "\n".join("    " + l for l in best["changelog"]))
            updates.append((info, best, edit))
        except Exception as exc:  # keep checking the other app, fail the job at the end
            failed = True
            print(f"{app}: ERROR {exc}", file=sys.stderr)

    write_output("pr_number", "")
    try:
        if failed:
            print("an app check failed; not opening or changing the weekly PR.")
        elif updates:
            print("updates for this week's PR: " + "; ".join(summary(i, b) for i, b, _ in updates))
            propose(updates)
            close_per_app_prs()
        else:
            print("no eligible updates this week; no PR.")
            stale = [pr for pr in open_prs() if pr["headRefName"] == BRANCH]
            for pr in stale:
                print(f"open weekly PR #{pr['number']} left as is.")
    except Exception as exc:
        failed = True
        print(f"ERROR {exc}", file=sys.stderr)
    finally:
        if not DRY_RUN:
            run("git", "checkout", "-f", "main", check=False)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
