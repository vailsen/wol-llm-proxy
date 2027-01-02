"""The part of the helper that manages models of Basalt and Strata."""

import hashlib
import http.server
import importlib.util
import json
import threading
import time
from pathlib import Path

import pytest

FILE = Path(__file__).parent.parent / "wol_llm_proxy/gpu_host/helper/wol_llm_models.py"
PACK = b"weights" * 200_000
CHECK = """#!/bin/sh
grep -q '"max-context": 6666' "$3" && { echo '{"errors": [{"message": "no such context"}]}'; exit 1; }
echo '{"ok": true}'
"""


@pytest.fixture
def mod():
    spec = importlib.util.spec_from_file_location("wol_llm_models", FILE)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def basalt(mod, tmp_path):
    folder = tmp_path / "models"
    folder.mkdir()
    for name in ("one", "two", "spare"):
        (folder / f"{name}.basalt").write_bytes(b"x")
    config = tmp_path / "basalt_config.json"
    config.write_text(json.dumps({"version": 2, "server": {"port": 8090}, "models": [
        {"alias": "basalt-one", "model": str(folder / "one.basalt"), "gpu": "0", "kv": "int8", "max-context": 8192,
         "idle-sleep": 300, "vision": "dynamic"},
        {"alias": "basalt-two", "model": str(folder / "two.basalt"), "max-context": 4096}]}))
    program = tmp_path / "basalt-inference"
    program.write_text(CHECK)
    program.chmod(0o755)
    return mod.Basalt([str(folder)], config, str(program), tmp_path / "state")


@pytest.fixture
def hub(mod, monkeypatch):
    """Hugging Face with one repository. It cuts the first answer short."""
    asked = []

    class Hub(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.path, self.headers.get("Range")))
            if self.path.startswith("/api/models/me/repo/tree"):
                body = json.dumps([
                    {"type": "file", "path": "README.md", "size": 3},
                    {"type": "file", "path": "q/new.basalt", "size": len(PACK), "lfs": {"oid": hashlib.sha256(PACK).hexdigest()}},
                    {"type": "file", "path": "bad.basalt", "size": len(PACK), "lfs": {"oid": "0" * 64}},
                    {"type": "file", "path": "../../evil.basalt", "size": 1, "lfs": {"oid": "0" * 64}}]).encode()
                self.send_response(200)
            elif "/resolve/main/" in self.path:
                start = int(self.headers["Range"][6:-1])
                body = PACK[start:]
                self.send_response(206)
            else:
                body = b"{}"
                self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            short = "/resolve/" in self.path and sum("/resolve/" in a[0] for a in asked) == 1
            self.wfile.write(body[:500_000] if short else body)

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(mod, "HUB", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(mod, "KEEP_FREE", 0)
    yield asked
    server.shutdown()


def finish(basalt):
    for _ in range(200):
        if not basalt.running():
            return basalt.job
        time.sleep(0.05)
    raise AssertionError("still running")


def test_overview(basalt):
    o = basalt.overview()
    assert [m["alias"] for m in o["models"]] == ["basalt-one", "basalt-two"] and o["models"][0]["context"] == 8192
    assert [Path(u["file"]).name for u in o["unused"]] == ["spare.basalt"] and o["folders"][0]["free"] > 0


def test_add_change_remove_and_undo(mod, basalt):
    spare = str(basalt.dirs[0] / "spare.basalt")
    before = basalt.config.read_text()
    basalt.add({"alias": "basalt-new", "file": spare, "context": 32768, "kv": "fp8", "gpu": "9", "model": "/etc/passwd"})
    new = json.loads(basalt.config.read_text())["models"][2]
    assert new == {"alias": "basalt-new", "model": spare, "gpu": "0", "idle-sleep": 300, "vision": "dynamic",
                   "max-context": 32768, "kv": "fp8"}
    basalt.change({"alias": "basalt-new", "context": 4096, "kv": ""})
    data = json.loads(basalt.config.read_text())
    assert data["models"][2]["max-context"] == 4096 and "kv" not in data["models"][2] and data["server"] == {"port": 8090}
    basalt.undo({})
    basalt.undo({})
    assert basalt.config.read_text() == before
    basalt.remove({"alias": "basalt-two"})
    with pytest.raises(mod.Problem, match="at least one"):
        basalt.remove({"alias": "basalt-one"})


@pytest.mark.parametrize("said", [
    {"alias": "basalt-one", "context": 4096}, {"alias": "a b", "context": 4096}, {"alias": "x", "context": True},
    {"alias": "x", "context": 10}, {"alias": "x", "context": 4096, "kv": "--flag"}, {"alias": "x", "context": 6666}])
def test_refused_settings_change_nothing(mod, basalt, said):
    before = basalt.config.read_text()
    with pytest.raises(mod.Problem):
        basalt.add({"file": str(basalt.dirs[0] / "spare.basalt"), **said})
    assert basalt.config.read_text() == before


def test_a_config_with_comments_is_left_alone(mod, basalt):
    basalt.config.write_text('{"models": [] // mine\n}')
    with pytest.raises(mod.Problem, match="by hand"):
        basalt.change({"alias": "x", "context": 4096})


def test_only_unused_model_files_are_deleted(mod, basalt, tmp_path):
    other = tmp_path / "other.basalt"
    other.write_text("x")
    (basalt.dirs[0] / "link.basalt").symlink_to(other)
    (basalt.dirs[0] / "mine.basalt.part").write_text("x")
    for name in (basalt.dirs[0] / "one.basalt", other, basalt.config, basalt.dirs[0] / "link.basalt",
                 basalt.dirs[0] / "../other.basalt", basalt.dirs[0] / "mine.basalt.part"):
        with pytest.raises(mod.Problem):
            basalt.delete({"file": str(name)})
    basalt.delete({"file": str(basalt.dirs[0] / "spare.basalt")})
    assert other.exists() and not (basalt.dirs[0] / "spare.basalt").exists()


def test_download_goes_on_after_a_cut(mod, basalt, hub, monkeypatch):
    monkeypatch.setattr(threading.Event, "wait", lambda self, t=None: None)
    assert [f["path"] for f in basalt.look({"repo": "me/repo"})["files"]] == ["q/new.basalt", "bad.basalt"]
    folder = str(basalt.dirs[0])
    basalt.download({"repo": "me/repo", "path": "q/new.basalt", "folder": folder})
    assert finish(basalt)["state"] == "done" and (basalt.dirs[0] / "new.basalt").read_bytes() == PACK
    assert [r for p, r in hub if "/resolve/" in p] == ["bytes=0-", "bytes=500000-"]
    assert not list(basalt.dirs[0].glob("*.part*"))


def test_a_half_download_is_continued_and_a_damaged_one_deleted(mod, basalt, hub):
    folder = basalt.dirs[0]
    hub.append(("/resolve/", None))   # no cut this time
    (folder / "new.basalt.part").write_bytes(PACK[:1000])
    (folder / "new.basalt.part.json").write_text(json.dumps({"repo": "me/repo", "path": "q/new.basalt", "total": len(PACK)}))
    assert basalt.overview()["partial"][0]["path"] == "q/new.basalt"
    basalt.download({"repo": "me/repo", "path": "q/new.basalt", "folder": str(folder)})
    assert finish(basalt)["state"] == "done" and hub[-1][1] == "bytes=1000-"
    basalt.download({"repo": "me/repo", "path": "bad.basalt", "folder": str(folder)})
    assert "damaged" in finish(basalt)["error"] and not list(folder.glob("bad*"))


@pytest.mark.parametrize("said", [{"repo": "../x"}, {"repo": "me/repo", "path": "../../evil.basalt"},
                                  {"repo": "me/repo", "path": "q/new.basalt", "folder": "/etc"}])
def test_bad_downloads(mod, basalt, hub, said):
    with pytest.raises(mod.Problem):
        basalt.download({"folder": str(basalt.dirs[0]), **said})


def test_strata_choice(mod, tmp_path):
    f = tmp_path / "model.env"
    f.write_text("FAMILY=qwen\nMODEL=IQ3_S\nCONTEXT=65536\n")
    s = mod.Strata(f)
    s.choose({"family": "coder", "model": "IQ1_M", "context": 32768})
    assert s.overview() == {"family": "coder", "model": "IQ1_M", "context": 32768}
    with pytest.raises(mod.Problem):
        s.choose({"family": "x\nLD_PRELOAD=y", "model": "m", "context": 32768})
    assert mod.act({"strata": s}, "strata", "overview", {})[0] == 404
