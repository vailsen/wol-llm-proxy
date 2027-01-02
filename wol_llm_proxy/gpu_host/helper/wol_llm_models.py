"""The part of wol-llm-helper that may change something: the models of Basalt and
Strata. Loaded only if you allowed it when installing the helper.

- Downloads `.basalt` files from Hugging Face into the folders you named, and
  deletes `.basalt` files there. It touches no other files.
- Adds, changes and removes models in Basalt's config file. Of an entry it sets
  the name, the file, the context size and the cache format, nothing else.
- Writes down which model Strata runs.

It cannot restart a service: the proxy does that over SSH.
"""

import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HUB = "https://huggingface.co"
REPO = re.compile(r"^[A-Za-z0-9][\w.-]{0,95}/[A-Za-z0-9][\w.-]{0,95}$")
PACK = re.compile(r"^[A-Za-z0-9][\w.+-]{0,180}\.basalt$")
PACK_PATH = re.compile(r"^([A-Za-z0-9][\w.+-]{0,180}/){0,4}[A-Za-z0-9][\w.+-]{0,180}\.basalt$")
ALIAS = re.compile(r"^[A-Za-z0-9][\w.:+-]{0,99}$")
WORD = re.compile(r"^[A-Za-z0-9][\w.-]{0,80}$")
KV = ("fp16", "int8", "fp8", "nvfp4", "k8v4")
CONTEXT = (2048, 4_194_304)
KEEP_FREE = 5 * 1024 ** 3
#: What a new model takes over from the first one in the config.
TAKEN_OVER = ("gpu", "idle-sleep", "idle-unload", "min-free-vram-mib", "vision")
CHUNK = 4 * 1024 * 1024
TRIES = 20
BACKUPS = 10


class Problem(Exception):
    """Something to tell the person."""


def hub(path, **query):
    url = HUB + path + ("?" + urllib.parse.urlencode(query) if query else "")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "wol-llm-helper"}), timeout=20) as r:
            return json.loads(r.read(20_000_000))
    except urllib.error.HTTPError as exc:
        raise Problem("Hugging Face does not know this, or it needs an account there" if exc.code in (401, 403, 404)
                      else "Hugging Face answered %d" % exc.code)
    except (OSError, ValueError) as exc:
        raise Problem("Hugging Face does not answer (%s)" % type(exc).__name__)


def context_of(value):
    if isinstance(value, bool) or not isinstance(value, int) or not CONTEXT[0] <= value <= CONTEXT[1]:
        raise Problem("context: a whole number from %d" % CONTEXT[0])
    return value


def matching(pattern, value, what):
    value = str(value or "")
    if not pattern.match(value):
        raise Problem("%s is not valid: %r" % (what, value[:80]))
    return value


class Basalt:
    def __init__(self, dirs, config="/etc/basalt/basalt_config.json", program="basalt-inference", state="/var/lib/wol-llm-helper"):
        self.dirs = [Path(d) for d in dirs]
        self.config, self.program, self.state = Path(config), program, Path(state)
        self.lock = threading.Lock()
        self.job = None            # the last download, finished or not
        self.stop = threading.Event()

    # ── what is there ───────────────────────────────────────────────────

    def read(self):
        try:
            data = json.loads(self.config.read_text())
        except OSError as exc:
            raise Problem("cannot read %s: %s" % (self.config, exc.strerror))
        except ValueError:
            raise Problem("%s holds comments or is no valid JSON, so it can only be edited by hand" % self.config)
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            raise Problem("%s has no list of models" % self.config)
        return data

    def path_of(self, entry):
        return self.config.parent / str(entry.get("model") or "")

    def files(self):
        return [f for d in self.dirs if d.is_dir() for f in sorted(d.iterdir())
                if PACK.match(f.name) and f.is_file() and not f.is_symlink()]

    def overview(self):
        data, used, models = self.read(), set(), []
        for e in data["models"]:
            path = self.path_of(e)
            used.add(os.path.realpath(path))
            models.append({"alias": e.get("alias") or path.stem, "file": str(path), "context": e.get("max-context"),
                           "kv": e.get("kv") or "", "size": path.stat().st_size if path.is_file() else None,
                           "ours": path.parent in self.dirs})
        folders = []
        for d in self.dirs:
            try:
                s = os.statvfs(d)
                folders.append({"path": str(d), "free": s.f_bavail * s.f_frsize, "writable": os.access(d, os.W_OK)})
            except OSError:
                folders.append({"path": str(d), "free": 0, "writable": False})
        job = self.job
        return {"models": models, "folders": folders, "download": dict(job) if job else None, "kv": KV,
                "unused": [{"file": str(f), "size": f.stat().st_size} for f in self.files() if os.path.realpath(f) not in used],
                "partial": [{"file": str(p), "size": p.stat().st_size, **self.note(p)} for d in self.dirs if d.is_dir()
                            for p in sorted(d.glob("*.basalt.part"))
                            if self.note(p) and not (self.running() and job["file"] + ".part" == str(p))]}

    @staticmethod
    def note(part):
        """Where a half download came from. Only ours have such a note."""
        try:
            said = json.loads(Path(str(part) + ".json").read_text())
            return {k: said[k] for k in ("repo", "path", "total")}
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def file(self, path):
        """A model file in one of the folders, by its full path."""
        hit = next((f for f in self.files() if str(f) == str(path)), None)
        if not hit:
            raise Problem("there is no such model file in the folders of the helper")
        return hit

    # ── Basalt's config file ────────────────────────────────────────────

    def write(self, data):
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / self.config.name
            draft.write_text(text)
            try:
                r = subprocess.run([self.program, "config", "check", str(draft), "--json"], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, timeout=60)
                wrong = [] if r.returncode == 0 else json.loads(r.stdout or b"{}").get("errors") or [
                    {"message": r.stderr.decode(errors="replace")[-300:] or "no reason given"}]
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise Problem("Basalt could not check the new settings (%s)" % type(exc).__name__)
        if wrong:
            raise Problem("Basalt refuses this: " + "; ".join(str(e.get("message")) for e in wrong)[:300])
        self.state.mkdir(parents=True, exist_ok=True)
        backup = self.state / ("basalt_config.%d.json" % time.time_ns())
        backup.write_bytes(self.config.read_bytes())
        backup.chmod(0o600)
        for old in sorted(self.state.glob("basalt_config.*.json"))[:-BACKUPS]:
            old.unlink()
        # In place: the folder belongs to root, and the file keeps its owner.
        with self.config.open("r+") as f:
            f.write(text)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())

    def undo(self, _):
        """Back to the config before the last change."""
        with self.lock:
            last = sorted(self.state.glob("basalt_config.*.json"))
            if not last:
                raise Problem("there is no earlier version")
            with self.config.open("r+b") as f:
                f.write(last[-1].read_bytes())
                f.truncate()
                f.flush()
                os.fsync(f.fileno())
            last[-1].unlink()

    def entry(self, data, alias):
        hit = next((e for e in data["models"] if (e.get("alias") or self.path_of(e).stem) == alias), None)
        if hit is None:
            raise Problem("Basalt has no model of this name")
        return hit

    @staticmethod
    def settle(entry, said):
        entry["max-context"] = context_of(said.get("context"))
        kv = said.get("kv") or ""
        if kv and kv not in KV:
            raise Problem("unknown cache format")
        entry.pop("kv", None)
        if kv:
            entry["kv"] = kv

    def add(self, said):
        alias, path = matching(ALIAS, said.get("alias"), "the name"), self.file(said.get("file"))
        with self.lock:
            data = self.read()
            if any((e.get("alias") or self.path_of(e).stem) == alias for e in data["models"]):
                raise Problem("Basalt already has a model of this name")
            entry = {"alias": alias, "model": str(path)}
            like = data["models"][0] if data["models"] else {"idle-sleep": 300, "idle-unload": 1800}
            entry.update((k, like[k]) for k in TAKEN_OVER if k in like)
            self.settle(entry, said)
            data["models"].append(entry)
            self.write(data)

    def change(self, said):
        with self.lock:
            data = self.read()
            self.settle(self.entry(data, said.get("alias")), said)
            self.write(data)

    def remove(self, said):
        """Out of the config. The file stays until `delete`."""
        with self.lock:
            data = self.read()
            entry = self.entry(data, said.get("alias"))
            if len(data["models"]) == 1:
                raise Problem("Basalt needs at least one model")
            data["models"].remove(entry)
            self.write(data)

    def delete(self, said):
        """A model file that Basalt's config does not name, or a half download."""
        name = str(said.get("file") or "")
        with self.lock:
            if name.endswith(".part"):
                part = next((p for d in self.dirs for p in d.glob("*.basalt.part") if str(p) == name and self.note(p)), None)
                if not part or (self.running() and self.job["file"] + ".part" == name):
                    raise Problem("there is no such half download")
                part.unlink()
                Path(name + ".json").unlink()
                return
            path = self.file(name)
            if any(os.path.realpath(self.path_of(e)) == os.path.realpath(path) for e in self.read()["models"]):
                raise Problem("a model of Basalt still uses this file")
            path.unlink()

    # ── Hugging Face ────────────────────────────────────────────────────

    def search(self, said):
        found = hub("/api/models", filter="basalt", search=str(said.get("text") or "")[:100], sort="downloads",
                    direction=-1, limit=30)
        return {"repos": [{"repo": m.get("id"), "downloads": m.get("downloads")} for m in found
                          if isinstance(m, dict) and REPO.match(str(m.get("id")))]}

    def packs(self, repo):
        matching(REPO, repo, "the repository")
        return [{"path": f["path"], "size": f["size"], "sha256": (f.get("lfs") or {}).get("oid")}
                for f in hub("/api/models/%s/tree/main" % repo, recursive="true")
                if isinstance(f, dict) and f.get("type") == "file" and PACK_PATH.match(str(f.get("path")))]

    def look(self, said):
        return {"files": self.packs(said.get("repo"))}

    def running(self):
        return bool(self.job and self.job["state"] == "running")

    def download(self, said):
        folder = next((d for d in self.dirs if str(d) == said.get("folder")), None)
        if folder is None:
            raise Problem("choose one of the folders")
        pack = next((f for f in self.packs(said.get("repo")) if f["path"] == said.get("path")), None)
        if not pack or not re.match(r"^[0-9a-f]{64}$", pack["sha256"] or ""):
            raise Problem("there is no such model file in this repository")
        target = folder / pack["path"].rsplit("/", 1)[-1]
        part = Path(str(target) + ".part")
        with self.lock:
            if self.running():
                raise Problem("another download is running")
            if target.exists():
                raise Problem("this file is there already")
            if part.exists() and self.note(part) != {"repo": said["repo"], "path": pack["path"], "total": pack["size"]}:
                raise Problem("%s is in the way, it comes from somewhere else" % part)
            have = part.stat().st_size if part.exists() else 0
            s = os.statvfs(folder)
            if pack["size"] - have + KEEP_FREE > s.f_bavail * s.f_frsize:
                raise Problem("not enough space in %s" % folder)
            try:
                Path(str(part) + ".json").write_text(json.dumps(
                    {"repo": said["repo"], "path": pack["path"], "total": pack["size"]}))
            except OSError as exc:
                raise Problem("cannot write to %s: %s" % (folder, exc.strerror))
            self.stop = threading.Event()
            self.job = {"id": secrets.token_hex(6), "repo": said["repo"], "path": pack["path"], "file": str(target),
                        "state": "running", "status": "", "done": have, "total": pack["size"], "error": ""}
            threading.Thread(target=self.fetch, args=(self.job, pack, target, part, self.stop), daemon=True).start()
            return {"id": self.job["id"], "file": str(target)}

    def cancel(self, _):
        self.stop.set()

    def fetch(self, job, pack, target, part, stop):
        url = "%s/%s/resolve/main/%s" % (HUB, job["repo"], urllib.parse.quote(pack["path"]))
        digest = hashlib.sha256()
        try:
            with part.open("ab+") as f:
                f.seek(0)
                job["status"] = "Checking what is there"
                done = 0
                while done < pack["size"]:
                    block = f.read(CHUNK)
                    if not block:
                        break
                    digest.update(block)
                    done += len(block)
                    if stop.is_set():
                        raise Problem("")
                job["status"], tries = "", 0
                while done < pack["size"]:
                    try:
                        ask = urllib.request.Request(url, headers={"User-Agent": "wol-llm-helper", "Range": "bytes=%d-" % done})
                        with urllib.request.urlopen(ask, timeout=60) as r:
                            if r.status != 206 and done:
                                raise Problem("Hugging Face cannot continue this download, delete it and start again")
                            while True:
                                block = r.read(CHUNK)
                                if not block:
                                    break
                                f.write(block)
                                digest.update(block)
                                done += len(block)
                                job["done"], tries = done, 0
                                if stop.is_set():
                                    raise Problem("")
                                if done > pack["size"]:
                                    raise Problem("the file is larger than announced")
                        if done < pack["size"]:
                            raise OSError("the connection ended early")
                    except urllib.error.HTTPError as exc:
                        if exc.code < 500 and exc.code != 429:
                            raise Problem("Hugging Face answered %d" % exc.code)
                        tries += 1
                    except (TimeoutError, ConnectionError, urllib.error.URLError, OSError) as exc:
                        if getattr(exc, "errno", None) in (5, 28, 30, 122):   # the disk, not the network
                            raise
                        tries += 1
                    if tries > TRIES:
                        raise Problem("Hugging Face does not answer any more")
                    if tries:
                        stop.wait(min(60, 2 ** min(tries, 6)))
                f.flush()
                os.fsync(f.fileno())
            note = Path(str(part) + ".json")
            if done != pack["size"] or digest.hexdigest() != pack["sha256"]:
                part.unlink()
                note.unlink()
                raise Problem("the file arrived damaged and was deleted, try again")
            part.rename(target)
            note.unlink()
            job["state"] = "done"
        except Problem as exc:
            job.update(state="failed" if str(exc) else "cancelled", error=str(exc))
        except Exception as exc:
            job.update(state="failed", error=getattr(exc, "strerror", None) or type(exc).__name__)

    actions = ("search", "look", "download", "cancel", "add", "change", "remove", "delete", "undo")


class Strata:
    """Strata runs one model. Its service downloads it when it starts."""

    def __init__(self, choice="/etc/strata/model.env"):
        self.choice = Path(choice)

    def overview(self):
        said = dict(line.split("=", 1) for line in self.choice.read_text().splitlines() if "=" in line)
        return {"family": said.get("FAMILY", ""), "model": said.get("MODEL", ""), "context": int(said.get("CONTEXT") or 0)}

    def choose(self, said):
        text = "FAMILY=%s\nMODEL=%s\nCONTEXT=%d\n" % (
            matching(WORD, said.get("family"), "the family"), matching(WORD, said.get("model"), "the build"),
            context_of(said.get("context")))
        try:
            with self.choice.open("r+") as f:
                f.write(text)
                f.truncate()
        except OSError as exc:
            raise Problem("cannot write %s: %s" % (self.choice, exc.strerror))

    actions = ("choose",)


def engines(dirs):
    """What there is to manage on this PC."""
    out = {}
    if dirs:
        out["basalt"] = Basalt(dirs)
    if Path("/etc/strata/model.env").exists():
        out["strata"] = Strata()
    return out


def overview(known):
    out = {}
    for name, engine in known.items():
        try:
            out[name] = engine.overview()
        except (Problem, OSError, ValueError) as exc:
            out[name] = {"problem": str(exc)}
    return out


def act(known, engine, action, said):
    """-> HTTP status, answer"""
    e = known.get(engine)
    if e is None or action not in e.actions:
        return 404, {"error": "no such action"}
    try:
        return 200, getattr(e, action)(said) or {"ok": True}
    except Problem as exc:
        return 400, {"error": str(exc)}
    except OSError as exc:
        return 500, {"error": exc.strerror or type(exc).__name__}
