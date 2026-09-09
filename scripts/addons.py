#!/usr/bin/env python3
"""MetaMod:Source / CounterStrikeSharp installer for the CS2 server chart.

    install  --game-dir <csgo dir>    download, extract or remove the frameworks
                                      and the configured plugin archives
    gameinfo --game-dir <csgo dir>    add or remove MetaMod's SearchPaths entry

Both are idempotent and both run on every boot: app_update restores gameinfo.gi
and can overwrite game/csgo, so "already done last time" is never a safe
assumption. They are two subcommands rather than one because the custom_files
merge sits between them - see the call sites in install_docker.sh.

NOTHING here is fatal, deliberately. The startup probe only knows whether the
game port opened, and a half-installed MetaMod is an excellent way to make sure
it never does - which turns "no plugins" into forty minutes of CrashLoopBackOff.
Every failure warns loudly, rolls back whatever it was part-way through, and
returns. A vanilla server that is up beats a modded one that is not.

Written for the python3 in the steamrt sniper image (3.9): no 3.10+ syntax, and
no tarfile extraction filters (3.12+), so path containment is checked by hand.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile

# Beside the content it describes, like steamapps/workshop/.cs2_workshop_state.json.
STATE_FILE = ".chart-addons.json"
DOWNLOAD_DIR = ".chart-download"

MM_DROP = "https://mms.alliedmods.net/mmsdrop/2.0"
MM_LATEST_POINTER = MM_DROP + "/mmsource-latest-linux"
CSS_RELEASES = "https://github.com/roflmuffin/CounterStrikeSharp/releases/download"
CSS_LATEST_API = "https://api.github.com/repos/roflmuffin/CounterStrikeSharp/releases/latest"

# GitHub's API rejects requests with no User-Agent outright.
USER_AGENT = "cs2-server-helm-chart"
TIMEOUT = 60
# "latest" answers are cached this long on the data volume. Not an optimisation:
# the GitHub API allows 60 unauthenticated calls an hour per source IP, and a pod
# in CrashLoopBackOff restarting every 30s would spend the whole quota in half an
# hour and then be rate-limited into never resolving again.
RESOLVE_TTL = 6 * 3600

# Proof that a framework is really on disk and not half-written. Checked as well
# as the state file, because app_update validate or a human clearing addons/ is
# invisible to a marker.
MM_SENTINEL = "addons/metamod/bin/linuxsteamrt64/metamod.2.cs2.so"
CSS_SENTINEL = "addons/counterstrikesharp/bin/linuxsteamrt64/counterstrikesharp.so"

# The paths each framework owns: cleared before a version change so an upgrade
# cannot leave half of the old one behind, and removed when it is disabled.
# Deliberately NOT the whole component directory - addons/counterstrikesharp/
# {configs,plugins} hold the operator's admin list and the configs CSS generates
# at runtime, and deleting those would be silent data loss on their hostPath.
MM_OWNED = [
    "addons/metamod/bin",
    "addons/metamod/metaplugins.ini",
    "addons/metamod/README.txt",
    "addons/metamod.vdf",
    "addons/metamod_x64.vdf",
]
# addons/metamod/counterstrikesharp.vdf is CSS's own loader, dropped into
# MetaMod's directory by the CSS archive. It has to go when CSS is disabled:
# leave that one file behind with MetaMod still enabled and CSS keeps loading.
CSS_OWNED = [
    "addons/counterstrikesharp/api",
    "addons/counterstrikesharp/bin",
    "addons/counterstrikesharp/dotnet",
    "addons/counterstrikesharp/gamedata",
    "addons/counterstrikesharp/lang",
    "addons/counterstrikesharp/shared",
    "addons/metamod/counterstrikesharp.vdf",
]

# The line to add to gameinfo.gi, and the pattern that recognises it however it
# was indented - loose enough to also match a hand-added copy, so we neither
# double-insert nor leave a stray behind on removal.
MM_SEARCHPATH = "\t\t\tGame\tcsgo/addons/metamod"
MM_SEARCHPATH_RE = re.compile(r"^\s*Game\s+csgo/addons/metamod\s*$")
LOW_VIOLENCE_RE = re.compile(r"^\s*Game_LowViolence\s+csgo_lv\b")
SEARCHPATHS_RE = re.compile(r"^\s*SearchPaths\s*$", re.IGNORECASE)
OPEN_BRACE_RE = re.compile(r"^\s*\{\s*$")

PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def log(msg):
    print(msg)
    sys.stdout.flush()


def warn(msg):
    log("WARNING: " + msg)


def env_bool(name):
    return os.environ.get(name, "false").strip().lower() == "true"


# --- fetching -----------------------------------------------------------------


def http_bytes(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        with open(dest, "wb") as fh:
            shutil.copyfileobj(resp, fh)
    if os.path.getsize(dest) == 0:
        raise ValueError("downloaded an empty file from %s" % url)
    return dest


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- extraction ---------------------------------------------------------------


def safe_target(dest, name):
    """Resolve an archive member against dest, refusing anything that escapes.

    Plugin archives come from operator-supplied URLs, so a member called
    ../../../../etc/cron.d/x is a case to handle, not to assume away. Python 3.12
    has tarfile filters for exactly this; 3.9 does not.
    """
    if name.startswith("/") or "\\" in name:
        raise ValueError("refusing absolute or windows-style member: %s" % name)
    target = os.path.realpath(os.path.join(dest, name))
    root = os.path.realpath(dest)
    if target != root and not target.startswith(root + os.sep):
        raise ValueError("archive member escapes the destination: %s" % name)
    return target


def archive_kind(path):
    """Decide by magic bytes, not by the URL suffix - release URLs carry query
    strings and inconsistent extensions."""
    with open(path, "rb") as fh:
        head = fh.read(6)
    if head[:4] == b"PK\x03\x04":
        return "zip"
    if head[:2] == b"\x1f\x8b" or head[:3] == b"BZh" or head[:6] == b"\xfd7zXZ\x00":
        return "tar"
    if head[:4] == b"Rar!" or head[:2] == b"7z":
        raise ValueError("rar/7z archives are not supported; repackage as zip or tar.gz")
    # tar has no leading magic; let tarfile decide.
    if tarfile.is_tarfile(path):
        return "tar"
    raise ValueError("unrecognised archive format")


def extract_zip(path, dest, written=None):
    """Unpack preserving the recorded unix mode.

    ZipFile.extract() does not restore permission bits, and the
    CounterStrikeSharp with-runtime build ships 16 files at 0755 - the dotnet
    muxer, createdump, and the runtime .so files. Extracting those 0644 is the
    difference between a plugin host that starts and one that does not.

    Every file written is appended to `written` (relative to dest) as it goes, so
    a caller can undo exactly what a half-finished extract left behind.
    """
    if written is None:
        written = []
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError("corrupt archive, first bad member: %s" % bad)
        for info in zf.infolist():
            target = safe_target(dest, info.filename)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                warn("skipping symlink in archive: %s" % info.filename)
                continue
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            written.append(info.filename.strip("/"))
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            # external_attr is 0 for zips written by some Windows tools; leave
            # the umask default there rather than chmod 000.
            if mode & 0o777:
                os.chmod(target, mode & 0o777)
    return written


def extract_tar(path, dest, written=None):
    if written is None:
        written = []
    with tarfile.open(path, "r:*") as tf:
        members = []
        for member in tf.getmembers():
            safe_target(dest, member.name)
            if member.issym() or member.islnk():
                link_base = os.path.dirname(member.name)
                safe_target(dest, os.path.join(link_base, member.linkname))
            if member.isfile():
                written.append(member.name.strip("/"))
            members.append(member)
        tf.extractall(dest, members=members)
    return written


def verify_archive(path):
    """Walk the whole stream before anything on disk is touched. This is what
    turns the most likely failure - a pod killed mid-download leaving a truncated
    archive - into "no change at all" rather than a rollback."""
    kind = archive_kind(path)
    if kind == "zip":
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ValueError("corrupt archive, first bad member: %s" % bad)
    else:
        with tarfile.open(path, "r:*") as tf:
            for _ in tf:
                pass
    return kind


def extract(path, dest, written=None):
    kind = archive_kind(path)
    os.makedirs(dest, exist_ok=True)
    if kind == "zip":
        return extract_zip(path, dest, written)
    return extract_tar(path, dest, written)


# --- state --------------------------------------------------------------------


def state_path(addons_dir):
    return os.path.join(addons_dir, STATE_FILE)


def load_state(addons_dir):
    try:
        with open(state_path(addons_dir), "r") as fh:
            state = json.load(fh)
    except (IOError, OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(addons_dir, state):
    """temp + os.replace, same as workshop.py: a pod killed mid-write must not
    leave a truncated state file that re-downloads everything on every boot."""
    os.makedirs(addons_dir, exist_ok=True)
    path = state_path(addons_dir)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


# Never removable, however they end up in a recorded path list. "addons" as an
# owned path is what an earlier version of this script recorded for a plugin
# archive rooted at addons/ - honouring it would delete both frameworks and this
# script's own state file.
UNREMOVABLE = {"", ".", "addons", "addons/" + STATE_FILE}


def remove_paths(game_dir, rel_paths):
    for rel in rel_paths:
        rel = str(rel).strip("/")
        if rel in UNREMOVABLE or rel.startswith(".."):
            warn("refusing to remove %r - it is not a path any one component owns."
                 % (rel or "the game directory"))
            continue
        target = os.path.join(game_dir, rel)
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target, ignore_errors=True)
        elif os.path.lexists(target):
            try:
                os.remove(target)
            except OSError:
                pass


def prune_empty_dirs(game_dir, rel_paths):
    """Drop directories a removed plugin left behind, deepest first. Stops at any
    directory that still has something in it, and never touches game_dir or
    addons/ themselves."""
    root = os.path.realpath(game_dir)
    seen = set()
    for rel in rel_paths:
        d = os.path.dirname(str(rel).strip("/"))
        while d and d not in UNREMOVABLE:
            seen.add(d)
            d = os.path.dirname(d)
    for rel in sorted(seen, key=lambda x: x.count("/"), reverse=True):
        target = os.path.realpath(os.path.join(game_dir, rel))
        if not target.startswith(root + os.sep) or not os.path.isdir(target):
            continue
        try:
            os.rmdir(target)
        except OSError:
            pass


# --- version resolution -------------------------------------------------------


def cached_resolve(state, key, resolver):
    """Return a resolved version, using the on-disk cache when it is fresh and
    falling back to a stale one when the network says no."""
    cache = state.get("resolved")
    if not isinstance(cache, dict):
        cache = {}
    entry = cache.get(key) if isinstance(cache.get(key), dict) else None
    now = time.time()
    if entry and now - entry.get("at", 0) < RESOLVE_TTL and entry.get("version"):
        return entry["version"], False
    try:
        version = resolver()
    except Exception as exc:
        if isinstance(exc, urllib.error.HTTPError) and exc.code == 403:
            warn("GitHub's API refused the request (HTTP 403).")
            warn("that is 60 unauthenticated calls an hour per source IP, and")
            warn("this node has spent them. Pin a version instead of 'latest'.")
        if entry and entry.get("version"):
            warn("could not resolve the latest %s (%s); using the cached %s."
                 % (key, exc, entry["version"]))
            return entry["version"], False
        raise
    cache[key] = {"version": version, "at": now}
    state["resolved"] = cache
    return version, True


def resolve_metamod(version, state):
    """Return (version, url) for a MetaMod:Source 2.x dev build.

    Accepts "2.0.0-git1462", a bare build number, or "latest". The 2.0 dev branch
    exists only as these drop tarballs - MetaMod's GitHub releases carry the 1.x
    stable line, which does not support Source 2 - so this host is the single
    source and a 404 is a bad pin, not something to fall back from.
    """
    version = (version or "").strip()
    if version.lower() == "latest":
        def resolver():
            name = http_bytes(MM_LATEST_POINTER).decode("utf-8", "replace").strip()
            match = re.match(r"^mmsource-(.+)-linux\.tar\.gz$", name)
            if not match:
                raise ValueError("unexpected mmsource-latest-linux content: %r" % name)
            return match.group(1)
        version, _ = cached_resolve(state, "metamod", resolver)
    elif re.match(r"^\d+$", version):
        version = "2.0.0-git" + version
    elif re.match(r"^git\d+$", version):
        version = "2.0.0-" + version
    return version, "%s/mmsource-%s-linux.tar.gz" % (MM_DROP, version)


def resolve_css(version, with_runtime, state):
    version = (version or "").strip().lstrip("v")
    if version.lower() == "latest":
        def resolver():
            data = json.loads(http_bytes(CSS_LATEST_API).decode("utf-8", "replace"))
            tag = str(data.get("tag_name", "")).lstrip("v")
            if not tag:
                raise ValueError("no tag_name in the CounterStrikeSharp API reply")
            return tag
        version, _ = cached_resolve(state, "counterstrikesharp", resolver)
    variant = "with-runtime-linux" if with_runtime else "linux"
    return version, "%s/v%s/counterstrikesharp-%s-%s.zip" % (
        CSS_RELEASES, version, variant, version)


# --- install ------------------------------------------------------------------


def fetch_verified(url, work_dir, expected_sha256=None):
    """Download and prove the archive is intact. Nothing on disk under game/csgo
    is touched until this has returned."""
    name = os.path.basename(url.split("?")[0]) or "archive"
    local = os.path.join(work_dir, name)
    log("Downloading %s" % url)
    download(url, local)
    if expected_sha256:
        actual = sha256_file(local)
        if actual.lower() != expected_sha256.strip().lower():
            raise ValueError("sha256 mismatch: expected %s, got %s"
                             % (expected_sha256, actual))
    verify_archive(local)
    return local


def install_component(game_dir, addons_dir, state, key, want, url, owned,
                      sentinel, work_dir, label):
    """Two-phase install. state=installing is written BEFORE anything is deleted
    and only becomes ok once the sentinel is on disk, so a pod killed at any
    point leaves a marker that forces a clean re-extract next boot."""
    current = state.get(key)
    if (isinstance(current, dict) and current.get("state") == "ok"
            and current.get("want") == want
            and os.path.exists(os.path.join(game_dir, sentinel))):
        log("%s %s already installed." % (label, want.get("version")))
        return

    archive = fetch_verified(url, work_dir)

    state[key] = {"state": "installing", "want": want, "url": url}
    save_state(addons_dir, state)

    remove_paths(game_dir, owned)
    try:
        # A merge over whatever survived, never a wipe of the whole tree: the
        # owned list above is deliberately narrow so operator data stays put.
        extract(archive, game_dir)
    except Exception:
        # A truncated metamod.2.cs2.so is strictly worse than no MetaMod - it
        # takes the game port with it. Leave nothing of ourselves behind.
        remove_paths(game_dir, owned)
        warn("rolled back the %s install; the server will boot without it." % label)
        raise
    finally:
        try:
            os.remove(archive)
        except OSError:
            pass

    if not os.path.exists(os.path.join(game_dir, sentinel)):
        remove_paths(game_dir, owned)
        raise ValueError("%s extracted but %s is missing" % (label, sentinel))

    state[key] = {"state": "ok", "want": want, "url": url, "at": int(time.time())}
    save_state(addons_dir, state)
    log("Installed %s %s" % (label, want.get("version")))


def disable_component(game_dir, addons_dir, state, key, owned, label):
    if key not in state:
        return
    remove_paths(game_dir, owned)
    del state[key]
    save_state(addons_dir, state)
    log("%s disabled: removed its files, kept any configs and plugins." % label)


def read_plugins():
    raw = os.environ.get("ADDONS_PLUGINS_JSON") or "[]"
    try:
        plugins = json.loads(raw)
    except ValueError as exc:
        warn("ADDONS_PLUGINS_JSON is not valid JSON (%s); skipping all plugins." % exc)
        return []
    if plugins is None:
        return []
    if not isinstance(plugins, list):
        warn("ADDONS_PLUGINS_JSON is not a list; skipping all plugins.")
        return []

    valid = []
    seen = set()
    for entry in plugins:
        if not isinstance(entry, dict):
            warn("plugin entry is not a mapping; skipping: %r" % (entry,))
            continue
        name = str(entry.get("name") or "").strip()
        url = str(entry.get("url") or "").strip()
        # A "sha256:" prefix is how GitHub and OCI digests are usually written,
        # so accept it rather than skipping the plugin over notation.
        sha256 = re.sub(r"(?i)^sha256:", "", str(entry.get("sha256") or "").strip())
        dest = str(entry.get("dest") or "").strip().strip("/")
        if not PLUGIN_NAME_RE.match(name):
            warn("plugin name %r must match [A-Za-z0-9._-]+; skipping." % name)
            continue
        if name in seen:
            warn("duplicate plugin name %r; skipping the second one." % name)
            continue
        if not url.startswith(("http://", "https://")):
            warn("plugin %s needs an http(s) url; skipping." % name)
            continue
        if sha256 and not SHA256_RE.match(sha256):
            warn("plugin %s has a malformed sha256; skipping." % name)
            continue
        if ".." in dest.split("/"):
            warn("plugin %s has a dest that escapes game/csgo; skipping." % name)
            continue
        seen.add(name)
        valid.append({"name": name, "url": url, "sha256": sha256, "dest": dest})
    return valid


def plugin_dest(name, members, dest_rel):
    """Where a plugin archive unpacks when dest is empty, worked out from what it
    actually contains.

    CounterStrikeSharp only loads plugins/<Dir>/<Dir>.dll, so getting this wrong
    is silent: the files land on disk and nothing ever loads them. The shapes
    that turn up in the wild:

      addons/...              a full tree      -> game/csgo
      counterstrikesharp/...  half a tree      -> addons/
      OnePlugin/OnePlugin.dll already wrapped  -> plugins/
      Foo.dll, lang/, ...     bare contents    -> plugins/<Foo>/

    The last one is the common case for a GitHub release zip, and the wrapper
    directory has to be named after the dll, not after the values entry, because
    that is the name CounterStrikeSharp looks for.
    """
    if dest_rel:
        return dest_rel
    tops = {m.strip("/").split("/")[0] for m in members if m.strip("/")}
    if tops == {"addons"}:
        return ""
    if tops == {"counterstrikesharp"}:
        return "addons"
    plugins = "addons/counterstrikesharp/plugins"
    # A single top-level directory is already the wrapper.
    if len(tops) == 1 and not any(m.strip("/") == list(tops)[0] for m in members):
        return plugins
    root_dlls = [m for m in members
                 if "/" not in m.strip("/") and m.lower().endswith(".dll")]
    if len(root_dlls) == 1:
        return "%s/%s" % (plugins, os.path.basename(root_dlls[0])[:-4])
    return "%s/%s" % (plugins, name)


def install_plugin(game_dir, addons_dir, state, entry, work_dir):
    installed = state.get("plugins")
    if not isinstance(installed, dict):
        installed = {}
    name = entry["name"]
    want = {"url": entry["url"], "sha256": entry["sha256"], "dest": entry["dest"]}
    current = installed.get(name)
    if isinstance(current, dict) and current.get("want") == want:
        log("Plugin %s already installed." % name)
        return

    archive = fetch_verified(entry["url"], work_dir, entry["sha256"] or None)

    # Peek before committing, so an archive with no explicit dest lands somewhere
    # CounterStrikeSharp will actually look.
    kind = archive_kind(archive)
    if kind == "zip":
        with zipfile.ZipFile(archive) as zf:
            members = [n for n in zf.namelist() if n.strip("/")]
    else:
        with tarfile.open(archive, "r:*") as tf:
            members = [m.name for m in tf if m.name.strip("/")]

    dest_rel = plugin_dest(name, members, entry["dest"])
    dest = safe_target(game_dir, dest_rel) if dest_rel else game_dir

    if isinstance(current, dict) and current.get("paths"):
        # Clear what the previous version of this plugin put down, so an upgrade
        # that renames files does not leave the old ones loading alongside.
        remove_paths(game_dir, current["paths"])
        prune_empty_dirs(game_dir, current["paths"])

    installed[name] = {"state": "installing", "want": want, "paths": []}
    state["plugins"] = installed
    save_state(addons_dir, state)

    written = []
    try:
        extract(archive, dest, written)
    except Exception:
        partial = [os.path.join(dest_rel, w) if dest_rel else w for w in written]
        remove_paths(game_dir, partial)
        prune_empty_dirs(game_dir, partial)
        warn("rolled back the %s install." % name)
        raise
    finally:
        try:
            os.remove(archive)
        except OSError:
            pass

    # Own the individual FILES, never a directory. A plugin archive rooted at
    # addons/ would otherwise record "addons" as its own, and removing it would
    # take both frameworks and this script's state file with it.
    owned = [os.path.join(dest_rel, w) if dest_rel else w for w in written]
    installed[name] = {"state": "ok", "want": want, "paths": owned,
                       "at": int(time.time())}
    state["plugins"] = installed
    save_state(addons_dir, state)
    log("Installed plugin %s into %s" % (name, dest_rel or "game/csgo"))


def prune_plugins(game_dir, addons_dir, state, wanted_names):
    """Remove plugins that are no longer in addons.plugins. Without this,
    deleting a list entry leaves the plugin loading forever."""
    installed = state.get("plugins")
    if not isinstance(installed, dict):
        return
    for name in sorted(set(installed) - set(wanted_names)):
        entry = installed.get(name)
        if isinstance(entry, dict) and entry.get("paths"):
            remove_paths(game_dir, entry["paths"])
            prune_empty_dirs(game_dir, entry["paths"])
        del installed[name]
        log("Removed plugin %s (no longer in addons.plugins)." % name)
    state["plugins"] = installed
    save_state(addons_dir, state)


def cmd_install(args):
    game_dir = os.path.abspath(args.game_dir)
    addons_dir = os.path.join(game_dir, "addons")
    work_dir = os.path.join(addons_dir, DOWNLOAD_DIR)

    metamod_enabled = env_bool("ADDONS_METAMOD_ENABLED")
    css_enabled = env_bool("ADDONS_CSS_ENABLED")
    css_with_runtime = env_bool("ADDONS_CSS_WITH_RUNTIME")
    plugins = read_plugins()

    state = load_state(addons_dir)
    if not (metamod_enabled or css_enabled or plugins or state):
        # Nothing enabled and nothing was ever installed: the common case.
        return 0

    if css_enabled and not metamod_enabled:
        warn("CounterStrikeSharp is enabled but MetaMod is not; it cannot load.")

    os.makedirs(addons_dir, exist_ok=True)
    shutil.rmtree(work_dir, ignore_errors=True)
    os.makedirs(work_dir, exist_ok=True)
    failures = 0

    try:
        if metamod_enabled:
            try:
                version, url = resolve_metamod(
                    os.environ.get("ADDONS_METAMOD_VERSION"), state)
                install_component(
                    game_dir, addons_dir, state, "metamod", {"version": version},
                    url, MM_OWNED, MM_SENTINEL, work_dir, "MetaMod:Source")
            except Exception as exc:
                failures += 1
                warn("MetaMod install failed: %s" % exc)
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                    warn("build numbers on mms.alliedmods.net are NOT contiguous -")
                    warn("git1400, git1404 and git1408 have never existed. Check")
                    warn("%s/ for a filename that is really there." % MM_DROP)
        else:
            disable_component(game_dir, addons_dir, state, "metamod",
                              MM_OWNED, "MetaMod:Source")

        if css_enabled:
            try:
                version, url = resolve_css(
                    os.environ.get("ADDONS_CSS_VERSION"), css_with_runtime, state)
                want = {"version": version, "with_runtime": css_with_runtime}
                install_component(
                    game_dir, addons_dir, state, "counterstrikesharp", want, url,
                    CSS_OWNED, CSS_SENTINEL, work_dir, "CounterStrikeSharp")
            except Exception as exc:
                failures += 1
                warn("CounterStrikeSharp install failed: %s" % exc)
        else:
            disable_component(game_dir, addons_dir, state, "counterstrikesharp",
                              CSS_OWNED, "CounterStrikeSharp")

        prune_plugins(game_dir, addons_dir, state, [p["name"] for p in plugins])
        for entry in plugins:
            try:
                install_plugin(game_dir, addons_dir, state, entry, work_dir)
            except Exception as exc:
                failures += 1
                warn("plugin %s install failed: %s" % (entry["name"], exc))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        save_state(addons_dir, state)

    if failures:
        warn("%d addon component(s) failed; the server boots without them." % failures)
        return 1
    return 0


# --- gameinfo.gi --------------------------------------------------------------


def write_atomic(path, lines):
    """A pod killed mid-write must not leave a truncated gameinfo.gi on the
    persisted volume - the engine parses that file before it opens a socket."""
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def find_insert_point(lines):
    """Where MetaMod's entry goes, and whether we are confident about it.

    The entry must be the FIRST Game entry in SearchPaths - the list is ordered
    and MetaMod loads from nowhere else, so lower down it simply does not load,
    with no error. Game_LowViolence has been the line directly above the first
    Game entry in every CS2 build so far and is what every guide anchors on.
    """
    for i, line in enumerate(lines):
        if LOW_VIOLENCE_RE.match(line):
            return i + 1
    # Fall back to the brace that opens SearchPaths. Still first in the list,
    # but a position nothing upstream has exercised, so say so.
    for i, line in enumerate(lines):
        if SEARCHPATHS_RE.match(line):
            for j in range(i + 1, min(i + 4, len(lines))):
                if OPEN_BRACE_RE.match(lines[j]):
                    warn("no 'Game_LowViolence csgo_lv' line in gameinfo.gi;")
                    warn("inserting at the top of SearchPaths instead. If MetaMod")
                    warn("does not load, CS2 has changed this file's layout.")
                    return j + 1
    return None


def cmd_gameinfo(args):
    """Add or remove the metamod SearchPaths entry.

    The rule is one total predicate: patch if and only if MetaMod is enabled AND
    a complete MetaMod is on disk; otherwise make sure the line is absent. That
    single test gives, for free, re-patching after app_update restores the file,
    the disable path, self-healing after a rolled-back install, and the guarantee
    that the engine is never pointed at an addons/metamod that is half-written.

    Removing the line IS the disable path. In Source 2 that entry is the loader -
    there is no server-plugin vdf - so once it is gone MetaMod cannot load
    whatever else is still on disk. addons/ itself is left alone, so toggling the
    flag back on costs nothing and destroys no operator state.
    """
    game_dir = os.path.abspath(args.game_dir)
    path = os.path.join(game_dir, "gameinfo.gi")
    want = (env_bool("ADDONS_METAMOD_ENABLED")
            and os.path.exists(os.path.join(game_dir, MM_SENTINEL)))

    try:
        with open(path, "r") as fh:
            lines = fh.read().splitlines()
    except (IOError, OSError) as exc:
        if not want:
            return 0
        warn("cannot read %s (%s); MetaMod will not load." % (path, exc))
        return 1

    present = [i for i, line in enumerate(lines) if MM_SEARCHPATH_RE.match(line)]

    if not want:
        if not present:
            return 0
        drop = set(present)
        write_atomic(path, [l for i, l in enumerate(lines) if i not in drop])
        log("Removed the MetaMod search path from gameinfo.gi.")
        return 0

    if present:
        log("gameinfo.gi already has the MetaMod search path.")
        return 0

    insert_at = find_insert_point(lines)
    if insert_at is None:
        warn("no SearchPaths block found in %s." % path)
        warn("CS2 has changed the gameinfo.gi layout and this chart can no longer")
        warn("tell where MetaMod's entry belongs. NOT guessing - the server will")
        warn("boot WITHOUT MetaMod and without any CounterStrikeSharp plugins.")
        return 1

    lines.insert(insert_at, MM_SEARCHPATH)
    write_atomic(path, lines)
    log("Patched gameinfo.gi: added Game csgo/addons/metamod")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")

    p_install = sub.add_parser("install")
    p_install.add_argument("--game-dir", required=True)
    p_install.set_defaults(func=cmd_install)

    p_gameinfo = sub.add_parser("gameinfo")
    p_gameinfo.add_argument("--game-dir", required=True)
    p_gameinfo.set_defaults(func=cmd_gameinfo)

    args = parser.parse_args()
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
