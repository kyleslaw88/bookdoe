"""P5-10: file-operation plan schema and plan API (Part XXIV); P5-11-4: the execute route.

Every test that plans through the API snapshots the library tree first and asserts it is
byte-for-byte and mtime-for-mtime identical afterwards; only a confirmed execute moves files.
"""
from __future__ import annotations

import ast
import dataclasses
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app import db
from app import main as main_module
from app.config import settings as base_settings
from app.main import app
from app.services import fileops, scanner

APP_DIR = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
def client():
    return TestClient(app)


def _tree(base: Path) -> dict:
    return {
        str(p.relative_to(base)): (p.is_dir(), None if p.is_dir() else p.stat().st_size, p.stat().st_mtime_ns,
                                   p.read_bytes() if p.is_file() else None)
        for p in sorted(base.rglob("*"))
    }


def _root(base: Path, name: str, mode: str = "managed", kind: str = "ebook", enabled: int = 1) -> dict:
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    rid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute(
            "INSERT INTO root_folders(id,name,path,media_kind,management_mode,monitor_default,enabled,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, name, str(path), kind, mode, 1, enabled, t, t),
        )
    return {"id": rid, "path": path}


def _book(root: dict, rel: str, *, kind: str = "ebook", title: str = "Dune", author: str = "Frank Herbert",
          flagged_managed: int = 0, content: bytes = b"book-bytes") -> str:
    """A work + asset + media_files row backed by a real file under the root."""
    path = root["path"] / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    wid, cid, aid, fid, t = db.uid(), db.uid(), db.uid(), db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO works(id,title,sort_title,metadata_status,added_at,updated_at) VALUES (?,?,?,?,?,?)", (wid, title, title, "resolved", t, t))
        c.execute("INSERT INTO contributors(id,name,sort_name,created_at,updated_at) VALUES (?,?,?,?,?)", (cid, author, author, t, t))
        c.execute("INSERT INTO work_contributors(work_id,contributor_id,role,ord) VALUES (?,?,?,?)", (wid, cid, "author", 0))
        c.execute("INSERT INTO media_assets(id,work_id,kind,format,status,added_at,updated_at) VALUES (?,?,?,?,?,?,?)", (aid, wid, kind, path.suffix.lstrip("."), "owned", t, t))
        c.execute(
            "INSERT INTO media_files(id,asset_id,path,relative_path,part_number,size_bytes,mtime,fingerprint,container,embedded_json,adopted,managed,missing,discovered_at,verified_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fid, aid, str(path), rel, 1, len(content), path.stat().st_mtime, "fp-1", path.suffix.lstrip("."), "{}", 0, flagged_managed, 0, t, t),
        )
    return fid


def _post(client, library: Path, params: dict, kind: str = "rename_move"):
    before = _tree(library)
    r = client.post("/api/v1/file-plans", json={"kind": kind, "params": params})
    assert _tree(library) == before, "planning must not touch the file tree"
    return r


def test_managed_file_plan_is_previewed_with_before_after_and_effects(client, tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "old/Dune.epub", flagged_managed=0)  # the media_files.managed flag is not the authority
    r = _post(client, lib, {"file_id": fid, "dest_relative": "Frank Herbert/Dune.epub", "retag": True})
    assert r.status_code == 200
    plan = r.json()
    assert plan["status"] == "previewed" and plan["refusals"] == [] and plan["executable"] is True
    step = plan["steps"][0]
    assert step["source_path"] == str(root["path"] / "old/Dune.epub")
    assert step["dest_path"] == str((root["path"] / "Frank Herbert/Dune.epub").resolve())
    assert step["status"] == "pending"
    assert step["expected"] == {"size": len(b"book-bytes"), "mtime": (root["path"] / "old/Dune.epub").stat().st_mtime,
                                "fingerprint": "fp-1", "root_id": root["id"], "dest_root_id": root["id"]}
    pv = plan["preview"]
    assert pv["items"][0]["before"] == step["source_path"] and pv["items"][0]["after"] == step["dest_path"]
    assert pv["effects"] == ["move", "database update", "retag"]
    assert any("would be created" in w for w in pv["warnings"])
    assert client.get(f"/api/v1/file-plans/{plan['id']}").json() == plan
    assert [p["id"] for p in client.get("/api/v1/file-plans").json()["items"]] == [plan["id"]]


def test_same_folder_rename_effects(client, tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "a/Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "a/Dune - Frank Herbert.epub"}).json()
    assert plan["preview"]["effects"] == ["rename", "database update"]
    assert plan["steps"][0]["op"] == "rename" and plan["refusals"] == []


def test_adopted_root_file_is_refused_and_unexecutable(client, tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "adopted", mode="adopt")
    fid = _book(root, "Dune.epub", flagged_managed=1)  # a lying flag must not matter
    r = _post(client, lib, {"file_id": fid, "dest_relative": "New/Dune.epub"})
    assert r.status_code == 200
    plan = r.json()
    assert plan["executable"] is False and plan["status"] == "previewed"
    assert any("adopted root" in x for x in plan["refusals"])


def test_observe_root_file_is_refused(client, tmp_path):
    lib = tmp_path / "lib"
    fid = _book(_root(lib, "observe", mode="observe"), "Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "x.epub"}).json()
    assert plan["executable"] is False and any("observe root" in x for x in plan["refusals"])


def test_destination_that_exists_is_refused(client, tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "Dune.epub")
    (root["path"] / "Taken.epub").write_bytes(b"other")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "Taken.epub"}).json()
    assert plan["executable"] is False and "Destination already exists" in plan["refusals"]


def test_destination_escaping_the_root_is_refused(client, tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "../outside/Dune.epub"}).json()
    assert plan["executable"] is False and any("escapes the root" in x for x in plan["refusals"])
    assert plan["steps"][0]["dest_path"] is None
    absolute = _post(client, lib, {"file_id": fid, "dest_relative": str(tmp_path / "abs.epub")}).json()
    assert any("escapes the root" in x for x in absolute["refusals"])


def test_destination_through_symlink_out_of_root_is_refused(client, tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "Dune.epub")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (root["path"] / "link").symlink_to(outside, target_is_directory=True)
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "link/Dune.epub"}).json()
    assert plan["executable"] is False and any("escapes the root" in x for x in plan["refusals"])


def test_destination_through_symlink_and_dotdot_resolves_as_the_filesystem_would(client, tmp_path):
    """'link/../x' is resolved on disk (link -> a/b, so it lands in a/), not collapsed lexically to x."""
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "Dune.epub")
    (root["path"] / "a" / "b").mkdir(parents=True)
    (root["path"] / "link").symlink_to(root["path"] / "a" / "b", target_is_directory=True)
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "link/../Dune.epub"}).json()
    assert plan["refusals"] == [] and plan["executable"] is True
    assert plan["steps"][0]["dest_path"] == str((root["path"] / "a" / "Dune.epub").resolve())


def test_destination_in_other_media_kind_root_is_refused(client, tmp_path):
    lib = tmp_path / "lib"
    ebooks = _root(lib, "ebooks")
    audio = _root(lib, "audio", kind="audiobook")
    fid = _book(ebooks, "Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "Dune.epub", "dest_root_id": audio["id"]}).json()
    assert plan["executable"] is False and any("holds audiobook files" in x for x in plan["refusals"])


def test_destination_in_adopted_root_is_refused(client, tmp_path):
    lib = tmp_path / "lib"
    managed = _root(lib, "managed")
    adopted = _root(lib, "adopted", mode="adopt")
    fid = _book(managed, "Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "Dune.epub", "dest_root_id": adopted["id"]}).json()
    assert plan["executable"] is False and any("adopted root" in x for x in plan["refusals"])


def test_cross_root_move_to_mixed_managed_root_is_allowed(client, tmp_path):
    lib = tmp_path / "lib"
    src = _root(lib, "managed")
    dst = _root(lib, "mixed", kind="mixed")
    fid = _book(src, "Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "Dune.epub", "dest_root_id": dst["id"]}).json()
    assert plan["refusals"] == [] and plan["preview"]["effects"] == ["move", "database update"]
    assert plan["steps"][0]["expected"]["dest_root_id"] == dst["id"]


def test_missing_source_and_same_path_are_refused(client, tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "Dune.epub")
    same = _post(client, lib, {"file_id": fid, "dest_relative": "Dune.epub"}).json()
    assert "Destination equals the source" in same["refusals"]
    (root["path"] / "Dune.epub").unlink()
    gone = _post(client, lib, {"file_id": fid, "dest_relative": "Other.epub"}).json()
    assert "Source file is missing on disk" in gone["refusals"] and gone["executable"] is False


def test_naming_template_matches_naming_preview(client, tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "inbox/whatever.epub", title="Dune: Messiah")
    wid = db.one("SELECT a.work_id FROM media_files f JOIN media_assets a ON a.id=f.asset_id WHERE f.id=?", (fid,))["work_id"]
    pv = client.get(f"/api/v1/naming/ebook/preview?work_id={wid}&ext=epub").json()
    plan = _post(client, lib, {"file_id": fid, "use_naming_template": True}).json()
    assert plan["refusals"] == []
    expected = (root["path"] / pv["folder"] / pv["files"][0]).resolve()
    assert Path(plan["steps"][0]["dest_path"]) == expected


def test_bad_requests_are_400_or_404_not_refusals(client, tmp_path):
    lib = tmp_path / "lib"
    fid = _book(_root(lib, "managed"), "Dune.epub")
    assert client.post("/api/v1/file-plans", json={"kind": "nope", "params": {}}).status_code == 400
    assert client.post("/api/v1/file-plans", json={"kind": "rename_move", "params": {"file_id": fid}}).status_code == 400
    both = {"file_id": fid, "dest_relative": "a.epub", "use_naming_template": True}
    assert client.post("/api/v1/file-plans", json={"kind": "rename_move", "params": both}).status_code == 400
    assert client.post("/api/v1/file-plans", json={"kind": "rename_move", "params": {"file_id": fid, "dest_relative": "a", "x": 1}}).status_code == 400
    assert client.post("/api/v1/file-plans", json={"kind": "rename_move", "params": {"file_id": "nope", "dest_relative": "a"}}).status_code == 404
    assert client.post("/api/v1/file-plans", json={"kind": "rename_move", "params": {}, "extra": 1}).status_code == 422
    assert client.get("/api/v1/file-plans/nope").status_code == 404
    assert client.get("/api/v1/file-plans").json() == {"items": []}


def test_cancel_plan_and_state_rules(client, tmp_path):
    lib = tmp_path / "lib"
    fid = _book(_root(lib, "managed"), "Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "New.epub"}).json()
    before = _tree(lib)
    r = client.post(f"/api/v1/file-plans/{plan['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and r.json()["executable"] is False
    assert _tree(lib) == before
    assert client.post(f"/api/v1/file-plans/{plan['id']}/cancel").status_code == 409
    assert client.post("/api/v1/file-plans/nope/cancel").status_code == 404
    assert [p["id"] for p in client.get("/api/v1/file-plans?status=cancelled").json()["items"]] == [plan["id"]]


def test_plan_expires_after_24h(client, tmp_path):
    lib = tmp_path / "lib"
    fid = _book(_root(lib, "managed"), "Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "New.epub"}).json()
    assert plan["expires_at"] - plan["created_at"] == fileops.PLAN_TTL_SECONDS == 24 * 3600
    with db.tx() as c:
        c.execute("UPDATE file_operation_plans SET expires_at=? WHERE id=?", (db.now() - 1, plan["id"]))
    stale = client.get(f"/api/v1/file-plans/{plan['id']}").json()
    assert stale["expired"] is True and stale["executable"] is False


def test_plan_steps_cascade_with_plan_and_creator_is_recorded(client, tmp_path):
    lib = tmp_path / "lib"
    fid = _book(_root(lib, "managed"), "Dune.epub")
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "New.epub"}).json()
    assert plan["created_by"] == db.one("SELECT created_by FROM file_operation_plans")["created_by"]
    with db.tx() as c:
        c.execute("DELETE FROM file_operation_plans WHERE id=?", (plan["id"],))
    assert db.one("SELECT COUNT(*) AS n FROM file_operation_steps")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM media_files")["n"] == 1  # deleting a plan never touches files


def _planner_source() -> str:
    """fileops.py up to the EXECUTOR section: the planner and preview code."""
    text = (APP_DIR / "services" / "fileops.py").read_text()
    head, marker, _ = text.partition("# EXECUTOR (P5-11-2)")
    assert marker, "fileops.py lost its EXECUTOR section marker"
    return head


def test_fileops_planner_is_read_only():
    """The planner must never mutate the filesystem: no os/shutil/Path mutation APIs.
    The executor's writes are held to its _step_* functions by tests/test_file_executor.py."""
    forbidden_attrs = {"rename", "renames", "replace", "unlink", "remove", "rmdir", "removedirs", "mkdir",
                       "makedirs", "write_text", "write_bytes", "touch", "link", "symlink", "symlink_to",
                       "hardlink_to", "copy", "copy2", "copyfile", "copytree", "move", "rmtree", "chmod",
                       "truncate", "utime"}
    for name in ("fileops.py",):
        tree = ast.parse(_planner_source())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                assert not any(m.split(".")[0] == "shutil" for m in mods), f"{name} imports shutil"
            if isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Attribute):
                    assert fn.attr not in forbidden_attrs, f"{name}:{node.lineno} calls .{fn.attr}()"
                if isinstance(fn, ast.Name) and fn.id == "open":
                    mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), None)
                    assert mode is None or (isinstance(mode, ast.Constant) and not set("wax+") & set(mode.value)), f"{name}:{node.lineno} opens for writing"
        text = _planner_source()
        assert "shutil" not in text and "os.rename" not in text and "os.unlink" not in text


def test_file_plan_routes_require_admin_and_csrf(tmp_path, monkeypatch):
    from app import auth as auth_module
    seen = {r.path: r for r in app.routes if getattr(r, "path", "").startswith("/api/v1/file-plans")}
    assert set(seen) == {"/api/v1/file-plans", "/api/v1/file-plans/{plan_id}", "/api/v1/file-plans/{plan_id}/cancel",
                         "/api/v1/file-plans/{plan_id}/execute"}
    for route in seen.values():
        deps = {d.call for d in route.dependant.dependencies}
        assert auth_module.require_admin in deps, route.path
        if "POST" in route.methods:
            assert auth_module.require_csrf in deps, route.path


# ---------------------------------------------------------------------------
# POST /api/v1/file-plans/{id}/execute (P5-11-4)
# ---------------------------------------------------------------------------

def _executable(lib: Path, rel: str = "old/Dune.epub") -> tuple[str, Path]:
    """A managed book whose row matches the file (real fingerprint), so verify passes."""
    fid = _book(_root(lib, "managed"), rel)
    path = lib / "managed" / rel
    with db.tx() as c:
        c.execute("UPDATE media_files SET fingerprint=? WHERE id=?", (scanner.fingerprint(path), fid))
    return fid, path


def _execute(client, plan_id: str, body=None, **kw):
    return client.post(f"/api/v1/file-plans/{plan_id}/execute", **({"json": body} if body is not None else {}), **kw)


def test_execute_with_confirm_runs_the_plan_and_returns_step_results(client, tmp_path):
    lib = tmp_path / "lib"
    fid, src = _executable(lib)
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "Frank Herbert/Dune.epub"}).json()
    r = _execute(client, plan["id"], {"confirm": True})
    assert r.status_code == 200, r.text
    out = r.json()
    dest = lib / "managed" / "Frank Herbert" / "Dune.epub"
    assert out["id"] == plan["id"] and out["status"] == "executed" and out["error"] is None
    assert [(s["id"], s["status"]) for s in out["steps"]] == [(plan["steps"][0]["id"], "done")]
    assert not src.exists() and dest.read_bytes() == b"book-bytes"
    assert db.one("SELECT path FROM media_files WHERE id=?", (fid,))["path"] == str(dest)
    step_id = plan["steps"][0]["id"]
    assert [(a["step_id"], a["event"]) for a in out["audit"]] == [(step_id, "start"), (step_id, "done")]
    [report] = out["verification"]
    assert report["step_id"] == step_id and report["ok"] is True and report["error"] is None
    assert {c["name"] for c in report["checks"]} >= {"verify_file", "dest_exists", "source_absent", "size", "db_path"}
    assert all(c["ok"] for c in report["checks"])
    assert client.get(f"/api/v1/file-plans/{plan['id']}").json()["status"] == "executed"


@pytest.mark.parametrize("body", [None, {}, {"confirm": False}, {"confirm": "true"}, {"confirm": 1}, {"confirm": None}])
def test_execute_without_confirm_true_is_400_and_changes_nothing(client, tmp_path, body):
    lib = tmp_path / "lib"
    fid, _ = _executable(lib)
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "New.epub"}).json()
    before = _tree(lib)
    r = _execute(client, plan["id"], body)
    assert r.status_code == 400, r.text
    assert "confirm" in r.json()["detail"]
    assert _tree(lib) == before
    assert client.get(f"/api/v1/file-plans/{plan['id']}").json()["status"] == "previewed"
    assert fileops.audit_trail(plan["id"]) == []


def test_execute_rejects_unknown_body_fields(client, tmp_path):
    lib = tmp_path / "lib"
    fid, _ = _executable(lib)
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "New.epub"}).json()
    assert _execute(client, plan["id"], {"confirm": True, "force": True}).status_code == 422
    assert client.get(f"/api/v1/file-plans/{plan['id']}").json()["status"] == "previewed"


@pytest.fixture
def local_mode(monkeypatch):
    replaced = dataclasses.replace(base_settings, auth_mode="local")
    monkeypatch.setattr(main_module, "settings", replaced)
    monkeypatch.setattr(auth_module, "settings", replaced)


def _signed_in(tmp_path) -> dict:
    """An admin, an adult and a kid, each signed in on its own client, plus an executable plan."""
    lib = tmp_path / "lib"
    fid, src = _executable(lib)
    admin, adult, kid, anon = TestClient(app), TestClient(app), TestClient(app), TestClient(app)
    csrf = {"X-CSRF-Token": admin.post("/api/v1/auth/setup", json={"username": "ada", "password": "a-very-long-admin-password"}).json()["csrf"]}
    out = {"lib": lib, "src": src, "admin": admin, "admin_csrf": csrf, "anon": anon}
    for name, client_, kind in (("adult", adult, "adult"), ("kid", kid, "kid")):
        r = admin.post("/api/v1/users", json={"username": name, "password": f"a-very-long-{name}-password", "account_type": kind}, headers=csrf)
        assert r.status_code == 201, r.text
        login = client_.post("/api/v1/auth/login", json={"username": name, "password": f"a-very-long-{name}-password"})
        assert login.status_code == 200, login.text
        out[name], out[f"{name}_csrf"] = client_, {"X-CSRF-Token": login.json()["csrf"]}
    assert db.one("SELECT access_scope FROM users WHERE username='kid'")["access_scope"] == "kids"
    plan = admin.post("/api/v1/file-plans", json={"kind": "rename_move", "params": {"file_id": fid, "dest_relative": "New.epub"}}, headers=csrf)
    out["plan_id"] = plan.json()["id"]
    return out


@pytest.mark.parametrize("who", ["adult", "kid"])
def test_execute_is_403_for_non_admin_and_kids_users(local_mode, tmp_path, who):
    s = _signed_in(tmp_path)
    before = _tree(s["lib"])
    for body in ({"confirm": True}, None):  # 403 comes first, even without confirm
        r = _execute(s[who], s["plan_id"], body, headers=s[f"{who}_csrf"])
        assert r.status_code == 403, r.text
    assert _tree(s["lib"]) == before
    assert db.one("SELECT status FROM file_operation_plans WHERE id=?", (s["plan_id"],))["status"] == "previewed"


def test_execute_needs_sign_in_and_csrf_then_runs_for_the_admin(local_mode, tmp_path):
    s = _signed_in(tmp_path)
    before = _tree(s["lib"])
    assert _execute(s["anon"], s["plan_id"], {"confirm": True}).status_code == 401
    assert _execute(s["admin"], s["plan_id"], {"confirm": True}).status_code == 403  # no CSRF token
    assert _tree(s["lib"]) == before
    r = _execute(s["admin"], s["plan_id"], {"confirm": True}, headers=s["admin_csrf"])
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    assert not s["src"].exists() and (s["lib"] / "managed" / "New.epub").is_file()


def test_execute_propagates_failed(client, tmp_path):
    """A precondition that no longer holds fails the step before any change: status failed."""
    lib = tmp_path / "lib"
    fid, src = _executable(lib)
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "New.epub"}).json()
    src.unlink()
    r = _execute(client, plan["id"], {"confirm": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "failed" and out["error"]
    assert [s["status"] for s in out["steps"]] == ["failed"]
    [report] = out["verification"]
    assert report["ok"] is False and report["phase"] == "preconditions" and report["error"]


def test_execute_propagates_rolled_back(client, tmp_path, monkeypatch):
    """A verify failure after the move reverses it: status rolled_back, the file is back."""
    lib = tmp_path / "lib"
    fid, src = _executable(lib)
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "Frank Herbert/Dune.epub"}).json()
    before = {k: v[:2] + v[3:] for k, v in _tree(lib).items()}
    monkeypatch.setattr(fileops.fileverify, "verify_file",
                        lambda file_id, deep=False: {"state": "changed", "checks": [{"name": "size", "ok": False}]})
    r = _execute(client, plan["id"], {"confirm": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "rolled_back" and "Verification failed" in out["error"]
    assert [s["status"] for s in out["steps"]] == ["rolled_back"]
    assert [a["event"] for a in out["audit"]] == ["start", "failed", "rolled_back"]
    [report] = out["verification"]
    assert report["ok"] is False and report["phase"] == "verify" and "verify_file" in report["error"]
    assert src.read_bytes() == b"book-bytes"
    assert {k: v[:2] + v[3:] for k, v in _tree(lib).items()} == before
    assert db.one("SELECT path FROM media_files WHERE id=?", (fid,))["path"] == str(src)


def test_execute_propagates_conflict_as_409(client, tmp_path):
    lib = tmp_path / "lib"
    fid, _ = _executable(lib)
    plan = _post(client, lib, {"file_id": fid, "dest_relative": "New.epub"}).json()
    assert _execute(client, plan["id"], {"confirm": True}).json()["status"] == "executed"
    after = _tree(lib)
    r = _execute(client, plan["id"], {"confirm": True})
    assert r.status_code == 409 and "executed" in r.json()["detail"]
    assert _tree(lib) == after
    cancelled = _post(client, lib, {"file_id": fid, "dest_relative": "Other.epub"}).json()
    client.post(f"/api/v1/file-plans/{cancelled['id']}/cancel")
    assert _execute(client, cancelled["id"], {"confirm": True}).status_code == 409
    assert _execute(client, "nope", {"confirm": True}).status_code == 404
    assert _tree(lib) == after
