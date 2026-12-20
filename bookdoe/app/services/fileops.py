"""File-operation plans (Part XXIV): PLAN, PREVIEW and EXECUTE.

The planner and preview sections are read-only: they record what *would* happen to a
library file and why a plan is (not) executable. The EXECUTOR section at the end is
the only code that changes a library file, and only inside its ``_step_*`` functions.
It re-validates every step (root, mode, drift against ``expected_json``) because a
stored plan is never trusted. ``tests/test_file_plans.py`` and
``tests/test_file_executor.py`` scan this file to keep it that way.
"""
from __future__ import annotations

import errno
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable

from .. import db
from . import files as files_service
from . import fileverify
from . import importer
from . import paths as path_guard
from . import scanner

log = logging.getLogger(__name__)

PLAN_TTL_SECONDS = 24 * 3600
CANCELLABLE = ("draft", "previewed", "approved")
ROOT_MODE_LABEL = {"adopt": "adopted root", "observe": "observe root", "managed": "managed root"}


class PlanError(ValueError):
    """The request itself is malformed (bad kind or params): HTTP 400, not a refusal."""


class PlanNotFound(LookupError):
    """Unknown plan or file id: HTTP 404."""


class PlanConflict(RuntimeError):
    """The plan is in a state that does not allow the action: HTTP 409."""


# ---------------------------------------------------------------------------
# rename_move builder
# ---------------------------------------------------------------------------

RENAME_MOVE_PARAMS = {"file_id", "dest_relative", "use_naming_template", "dest_root_id", "retag"}


def _validated_rename_move_params(params: dict[str, Any]) -> dict[str, Any]:
    unknown = set(params) - RENAME_MOVE_PARAMS
    if unknown:
        raise PlanError(f"Unknown rename_move parameter(s): {', '.join(sorted(unknown))}")
    file_id = params.get("file_id")
    if not isinstance(file_id, str) or not file_id:
        raise PlanError("file_id is required")
    dest_relative = params.get("dest_relative")
    template = params.get("use_naming_template", False)
    if not isinstance(template, bool):
        raise PlanError("use_naming_template must be a boolean")
    if bool(dest_relative) == template:
        raise PlanError("Give exactly one of dest_relative or use_naming_template: true")
    if dest_relative is not None and not isinstance(dest_relative, str):
        raise PlanError("dest_relative must be a string")
    dest_root_id = params.get("dest_root_id")
    if dest_root_id is not None and not isinstance(dest_root_id, str):
        raise PlanError("dest_root_id must be a string")
    retag = params.get("retag", False)
    if not isinstance(retag, bool):
        raise PlanError("retag must be a boolean")
    out: dict[str, Any] = {"file_id": file_id, "retag": retag}
    if dest_relative:
        out["dest_relative"] = dest_relative
    if template:
        out["use_naming_template"] = True
    if dest_root_id:
        out["dest_root_id"] = dest_root_id
    return out


def _template_relative(file_row: dict[str, Any], kind: str) -> str:
    """Folder/file for *file_row* from the naming template, as ``preview_name`` renders it."""
    template = dict(db.one("SELECT * FROM naming_templates WHERE media_kind=?", (kind,)) or {})
    if not template:
        raise ValueError(f"No naming template for media kind '{kind}'")
    ctx = importer._work_context(file_row["work_id"])
    opts = importer._template_opts(template)
    ext = Path(file_row["path"]).suffix.lower().lstrip(".")
    siblings = db.one("SELECT COUNT(*) AS n FROM media_files WHERE asset_id=?", (file_row["asset_id"],))["n"]
    part = file_row["part_number"] if siblings > 1 else None
    file_tpl = template["multipart_template"] if part and template.get("multipart_template") else template["file_template"]
    folder = importer._render(template["folder_template"], ctx, ext="", part=None, **opts)
    name = importer._render(file_tpl, ctx, ext=ext, part=part, **opts)
    return str(Path(folder) / name)


def _first_missing_ancestor_blocker(dest: Path, root: Path) -> bool:
    """True if an existing ancestor of *dest* (inside the root) is not a directory."""
    for parent in dest.parents:
        if parent == root or root not in parent.parents:
            return False
        if parent.exists() or parent.is_symlink():
            return not parent.is_dir()
    return False


def _build_rename_move(params: dict[str, Any]) -> dict[str, Any]:
    params = _validated_rename_move_params(params)
    file_row = db.one(
        """SELECT f.*, a.kind AS asset_kind, a.work_id AS work_id
           FROM media_files f JOIN media_assets a ON a.id=f.asset_id WHERE f.id=?""",
        (params["file_id"],),
    )
    if not file_row:
        raise PlanNotFound("File not found")

    refusals: list[str] = []
    warnings: list[str] = []
    source = Path(file_row["path"])

    # Source: the containing root row is the authority, never media_files.managed.
    src_root_res = files_service._resolve_root(file_row["path"])
    mutable, reason = files_service.is_mutable(file_row)
    if not mutable:
        refusals.append(f"Source is not mutable: {reason}")
    src_resolved: Path | None = None
    expected: dict[str, Any] = {}
    if src_root_res.root is not None:
        src_resolved = path_guard.resolve_safe(Path(src_root_res.root["path"]), source)
    if src_resolved is None or not src_resolved.is_file():
        if mutable:
            refusals.append("Source file is missing on disk")
        src_resolved = None
    else:
        st = src_resolved.stat()
        expected = {
            "size": st.st_size,
            "mtime": st.st_mtime,
            "fingerprint": file_row["fingerprint"],
            "root_id": src_root_res.root["id"],
        }
        if not file_row["verified_at"]:
            warnings.append("Source file has not been verified since it was discovered")

    # Destination root: explicit, or the root that already contains the source.
    dest_root: dict[str, Any] | None
    if params.get("dest_root_id"):
        dest_root = db.one("SELECT * FROM root_folders WHERE id=?", (params["dest_root_id"],))
        if dest_root is None:
            refusals.append("Destination root does not exist")
    else:
        # _resolve_root returns a narrow row; the media_kind check needs the full one.
        dest_root = db.one("SELECT * FROM root_folders WHERE id=?", (src_root_res.root["id"],)) if src_root_res.root else None
        if dest_root is None:
            refusals.append("Destination root cannot be determined: the source is outside every root")
    if dest_root is not None:
        if not dest_root["enabled"]:
            refusals.append("Destination root is disabled")
        elif dest_root["management_mode"] != "managed":
            label = ROOT_MODE_LABEL.get(dest_root["management_mode"], dest_root["management_mode"])
            refusals.append(f"Destination root is not managed ({label})")
        if dest_root["media_kind"] not in (file_row["asset_kind"], "mixed"):
            refusals.append(
                f"Destination root holds {dest_root['media_kind']} files, but this file is an {file_row['asset_kind']}"
            )

    # Destination path.
    rel: str | None = params.get("dest_relative")
    if params.get("use_naming_template"):
        try:
            rel = _template_relative(file_row, file_row["asset_kind"])
        except ValueError as exc:
            refusals.append(f"Naming template could not be rendered: {exc}")
            rel = None
    dest_abs: Path | None = None
    if rel is not None and dest_root is not None:
        root_path = Path(dest_root["path"])
        if Path(rel).is_absolute() or not rel.strip():
            refusals.append("Destination escapes the root: it must be a relative path")
        else:
            # No lexical normpath first: resolve_safe resolves on disk, so "link/../x" lands
            # where the filesystem would put it (next to the link's target), not next to the link.
            dest_abs = path_guard.resolve_safe(root_path, root_path / rel)
            if dest_abs is None or dest_abs == root_path.resolve():
                refusals.append("Destination escapes the root")
                dest_abs = None
            elif src_resolved is not None and dest_abs == src_resolved:
                refusals.append("Destination equals the source")
            elif dest_abs.exists() or dest_abs.is_symlink():
                refusals.append("Destination already exists")
            elif _first_missing_ancestor_blocker(dest_abs, root_path.resolve()):
                refusals.append("A parent of the destination is not a directory")
            elif not dest_abs.parent.exists():
                warnings.append("Destination folder does not exist yet and would be created")
            if dest_abs is not None and src_resolved is not None and dest_abs.suffix.lower() != src_resolved.suffix.lower():
                warnings.append("Destination changes the file extension")

    effects: list[str] = []
    if dest_abs is not None:
        same_dir = src_resolved is not None and dest_abs.parent == src_resolved.parent
        effects.append("rename" if same_dir else "move")
    else:
        effects.append("rename/move")
    effects.append("database update")
    if params["retag"]:
        effects.append("retag")

    step = {
        "op": "move" if "move" in effects else "rename",
        "file_id": file_row["id"],
        "source_path": file_row["path"],
        "dest_path": str(dest_abs) if dest_abs is not None else None,
        "expected": {**expected, "dest_root_id": dest_root["id"] if dest_root else None} if expected else {},
        "effects": {"effects": effects, "warnings": warnings},
    }
    after = str(dest_abs) if dest_abs is not None else "an unresolved destination"
    return {
        "params": params,
        "steps": [step],
        "refusals": list(dict.fromkeys(refusals)),
        "summary": f"{effects[0].capitalize()} {file_row['path']} -> {after}",
    }


# kind -> builder(params) -> {"params", "steps", "refusals", "summary"}. Builders only
# read; a new plan kind is added by registering it here.
BUILDERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "rename_move": _build_rename_move,
}


# ---------------------------------------------------------------------------
# Plan storage and API
# ---------------------------------------------------------------------------

def _serialize(plan: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    refusals = db.json_load(plan["refusals_json"], [])
    expired = plan["expires_at"] <= db.now()
    out = {
        "id": plan["id"],
        "kind": plan["kind"],
        "status": plan["status"],
        "params": db.json_load(plan["params_json"], {}),
        "summary": plan["summary"],
        "refusals": refusals,
        "created_by": plan["created_by"],
        "created_at": plan["created_at"],
        "updated_at": plan["updated_at"],
        "expires_at": plan["expires_at"],
        "expired": expired,
        # A hint for the UI only: the executor re-validates everything regardless.
        "executable": plan["status"] in ("previewed", "approved") and not refusals and not expired,
        "steps": [
            {
                "id": s["id"], "ord": s["ord"], "op": s["op"], "file_id": s["file_id"],
                "source_path": s["source_path"], "dest_path": s["dest_path"],
                "expected": db.json_load(s["expected_json"], {}),
                "effects": db.json_load(s["effects_json"], {}),
                "status": s["status"],
            }
            for s in steps
        ],
    }
    out["preview"] = preview(out)
    return out


def preview(plan: dict[str, Any]) -> dict[str, Any]:
    """Before/after paths, expected effects, warnings and refusals for a serialized plan."""
    items = []
    for s in plan["steps"]:
        info = s.get("effects") or {}
        items.append({
            "file_id": s["file_id"],
            "before": s["source_path"],
            "after": s["dest_path"],
            "effects": info.get("effects", []),
            "warnings": info.get("warnings", []),
        })
    return {
        "items": items,
        "effects": [e for i in items for e in i["effects"]],
        "warnings": [w for i in items for w in i["warnings"]],
        "refusals": plan["refusals"],
    }


def get_plan(plan_id: str) -> dict[str, Any]:
    plan = db.one("SELECT * FROM file_operation_plans WHERE id=?", (plan_id,))
    if not plan:
        raise PlanNotFound("Plan not found")
    steps = db.all("SELECT * FROM file_operation_steps WHERE plan_id=? ORDER BY ord", (plan_id,))
    return _serialize(plan, steps)


def list_plans(status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    where, args = ("WHERE status=?", (status,)) if status else ("", ())
    rows = db.all(
        f"SELECT id FROM file_operation_plans {where} ORDER BY created_at DESC LIMIT ?",  # nosec B608
        (*args, max(1, min(limit, 500))),
    )
    return [get_plan(r["id"]) for r in rows]


def create_plan(kind: str, params: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    """Build, store and preview a plan. Refusals are stored on the plan, not raised."""
    builder = BUILDERS.get(kind)
    if builder is None:
        raise PlanError(f"Unknown plan kind '{kind}'")
    built = builder(params)
    plan_id, t = db.uid(), db.now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO file_operation_plans(id,kind,status,params_json,summary,refusals_json,created_by,created_at,updated_at,expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (plan_id, kind, "previewed", db.json_dump(built["params"]), built["summary"],
             db.json_dump(built["refusals"]), (user or {}).get("id"), t, t, t + PLAN_TTL_SECONDS),
        )
        for i, s in enumerate(built["steps"]):
            conn.execute(
                "INSERT INTO file_operation_steps(id,plan_id,ord,op,file_id,source_path,dest_path,expected_json,effects_json,status) "
                "VALUES (?,?,?,?,?,?,?,?,?,'pending')",
                (db.uid(), plan_id, i, s["op"], s["file_id"], s["source_path"], s["dest_path"],
                 db.json_dump(s["expected"]), db.json_dump(s["effects"])),
            )
    return get_plan(plan_id)


def cancel_plan(plan_id: str) -> dict[str, Any]:
    """Mark a not-yet-running plan cancelled. Touches only the plan row."""
    with db.tx() as conn:
        row = conn.execute("SELECT status FROM file_operation_plans WHERE id=?", (plan_id,)).fetchone()
        if not row:
            raise PlanNotFound("Plan not found")
        if row["status"] not in CANCELLABLE:
            raise PlanConflict(f"A plan that is {row['status']} cannot be cancelled")
        conn.execute("UPDATE file_operation_plans SET status='cancelled',updated_at=? WHERE id=?", (db.now(), plan_id))
    return get_plan(plan_id)


# ---------------------------------------------------------------------------
# EXECUTOR (P5-11-2)
# ---------------------------------------------------------------------------
# Every filesystem write of a plan is in a _step_* function below and nowhere else in
# this module. Order per step: re-check preconditions, mkdir, move, the database, then
# VERIFY; a failed database update or verify (or a later step's failure) rolls back every
# done step in reverse order. Cross-device moves are refused (P5-11b).

# One plan at a time in this process; the claim also refuses while another plan is
# executing (any process), so two plans never touch the same file at once.
_EXECUTOR_LOCK = threading.Lock()


class StepRefused(RuntimeError):
    """A precondition does not hold at execute time; nothing on disk was changed."""


def _claim(plan_id: str) -> None:
    """previewed -> executing in one IMMEDIATE transaction, or raise. Refusals change nothing."""
    t = db.now()
    with db.tx() as conn:
        row = conn.execute(
            "SELECT status,refusals_json,expires_at FROM file_operation_plans WHERE id=?", (plan_id,)
        ).fetchone()
        if not row:
            raise PlanNotFound("Plan not found")
        if row["status"] != "previewed":
            raise PlanConflict(f"A plan that is {row['status']} cannot be executed")
        if row["expires_at"] <= t:
            raise PlanConflict("The plan has expired; create a new one")
        if db.json_load(row["refusals_json"], []):
            raise PlanConflict("The plan has refusals and cannot be executed")
        if conn.execute("SELECT 1 FROM file_operation_plans WHERE status='executing' AND id<>? LIMIT 1", (plan_id,)).fetchone():
            raise PlanConflict("Another plan is executing")
        cur = conn.execute(
            "UPDATE file_operation_plans SET status='executing',updated_at=? WHERE id=? AND status='previewed'", (t, plan_id)
        )
        if cur.rowcount != 1:
            raise PlanConflict("The plan was claimed by another executor")


def _managed_root(root_id: str | None, which: str) -> dict[str, Any]:
    root = db.one("SELECT * FROM root_folders WHERE id=?", (root_id,)) if root_id else None
    if root is None:
        raise StepRefused(f"{which} root no longer exists")
    if not root["enabled"]:
        raise StepRefused(f"{which} root is disabled")
    if root["management_mode"] != "managed":
        label = ROOT_MODE_LABEL.get(root["management_mode"], root["management_mode"])
        raise StepRefused(f"{which} root is not managed ({label})")
    return root


def _nearest_existing(path: Path) -> Path:
    for p in (path, *path.parents):
        if p.exists():
            return p
    return Path("/")


def _check_preconditions(step: dict[str, Any]) -> dict[str, Any]:
    """Re-validate one stored step against the disk and the database; raise StepRefused."""
    expected = db.json_load(step["expected_json"], {})
    if step["op"] not in ("move", "rename") or not step["dest_path"] or not expected:
        raise StepRefused("The step is incomplete and cannot be executed")
    file_row = db.one("SELECT * FROM media_files WHERE id=?", (step["file_id"],))
    if file_row is None:
        raise StepRefused("The file no longer exists in the library")
    if file_row["path"] != step["source_path"]:
        raise StepRefused("The file's path changed since planning")

    src_root = _managed_root(expected.get("root_id"), "Source")
    # The containing root, not only the stored id: a nested root added since planning wins.
    containing = files_service._resolve_root(step["source_path"]).root
    if containing is None or containing["id"] != src_root["id"]:
        raise StepRefused("Source is no longer inside the planned root")
    dest_root = _managed_root(expected.get("dest_root_id"), "Destination")

    src = path_guard.resolve_safe(Path(src_root["path"]), Path(step["source_path"]))
    if src is None or not fileverify.is_file(src):
        raise StepRefused("Source file is missing on disk")
    st = src.stat()
    if st.st_size != expected.get("size"):
        raise StepRefused("Source size changed since planning")
    if expected.get("mtime") is None or abs(st.st_mtime - expected["mtime"]) > fileverify.MTIME_TOLERANCE:
        raise StepRefused("Source modification time changed since planning")
    if scanner.fingerprint(src) != expected.get("fingerprint"):
        raise StepRefused("Source fingerprint changed since planning")

    root_real = Path(dest_root["path"]).resolve()
    dest = Path(step["dest_path"])
    # The stored destination is already resolved, so any symlink along it now changes the
    # result: no symlink is followed for a destination.
    if not dest.is_absolute() or dest == root_real or path_guard.resolve_safe(root_real, dest) != dest:
        raise StepRefused("Destination escapes the root")
    if dest.exists() or dest.is_symlink():
        raise StepRefused("Destination already exists")
    if _first_missing_ancestor_blocker(dest, root_real):
        raise StepRefused("A parent of the destination is not a directory")
    if _nearest_existing(dest.parent).stat().st_dev != st.st_dev:
        raise StepRefused("Destination is on another filesystem; cross-device moves are not supported yet")
    return {"file": file_row, "src": src, "dest": dest, "dest_root": root_real}


def _step_mkdir(root_real: Path, folder: Path) -> list[Path]:
    """Create the missing folders up to *folder*, only inside the root; returns those created."""
    if folder != root_real and root_real not in folder.parents:
        raise StepRefused("Destination folder is outside the root")
    missing = []
    for p in (folder, *folder.parents):
        if p == root_real or p.exists():
            break
        if p.is_symlink():
            raise StepRefused("A parent of the destination is a dangling symlink")
        missing.append(p)
    created: list[Path] = []
    try:
        for p in reversed(missing):
            os.mkdir(p)
            created.append(p)
    except OSError:
        _step_rmdirs(created)
        raise
    return created


def _step_rmdirs(created: list[Path]) -> None:
    """Undo _step_mkdir: remove the folders it created, deepest first, if still empty."""
    for p in reversed(created):
        try:
            os.rmdir(p)
        except OSError as exc:
            log.warning("Could not remove folder %s while undoing a plan step: %s", p, exc)


def _step_move(src: Path, dest: Path) -> None:
    try:
        os.rename(src, dest)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise StepRefused("Destination is on another filesystem; cross-device moves are not supported yet") from exc
        raise


def _step_unmove(src: Path, dest: Path) -> None:
    """Reverse _step_move; never overwrites a file that appeared at the source meanwhile."""
    if src.exists() or src.is_symlink():
        raise FileExistsError(errno.EEXIST, "Something now exists at the source path", str(src))
    os.rename(dest, src)


def _step_db_update_path(step: dict[str, Any], dest: Path, root_real: Path) -> None:
    """media_files.path and relative_path, and the step's status, in one transaction."""
    with db.tx() as conn:
        cur = conn.execute(
            "UPDATE media_files SET path=?,relative_path=? WHERE id=? AND path=?",
            (str(dest), str(dest.relative_to(root_real)), step["file_id"], step["source_path"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("The file's database row changed during the move")
        conn.execute("UPDATE file_operation_steps SET status='done' WHERE id=?", (step["id"],))


# Columns a step (its path update and the VERIFY's verify_file) may change; a rollback
# writes them back from the snapshot taken before the step.
_RESTORED_COLUMNS = ("path", "relative_path", "verified_at", "missing", "integrity_state", "integrity_detail_json")


def _step_db_restore(step: dict[str, Any], snapshot: dict[str, Any], dest: Path) -> None:
    """Undo _step_db_update_path (and the verify's writes); the step becomes rolled_back."""
    sets = ",".join(f"{c}=?" for c in _RESTORED_COLUMNS)
    with db.tx() as conn:
        cur = conn.execute(
            f"UPDATE media_files SET {sets} WHERE id=? AND path=?",  # nosec B608 - fixed column names
            (*(snapshot[c] for c in _RESTORED_COLUMNS), step["file_id"], str(dest)),
        )
        if cur.rowcount != 1:
            raise RuntimeError("The file's database row changed after the move")
        conn.execute("UPDATE file_operation_steps SET status='rolled_back' WHERE id=?", (step["id"],))


def _set_step_status(step_id: str, status: str) -> None:
    with db.tx() as conn:
        conn.execute("UPDATE file_operation_steps SET status=? WHERE id=?", (status, step_id))


# ---------------------------------------------------------------------------
# AUDIT (P5-11-3)
# ---------------------------------------------------------------------------
# Every step writes start, then done or failed, and rolled_back when it is reversed.

def _audit(plan_id: str, step_id: str | None, event: str, **detail: Any) -> None:
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO file_operation_audit(plan_id,step_id,event,detail_json,created_at) VALUES (?,?,?,?,?)",
            (plan_id, step_id, event, db.json_dump(detail), db.now()),
        )


def audit_trail(plan_id: str) -> list[dict[str, Any]]:
    """The plan's audit rows in the order they were written."""
    rows = db.all("SELECT * FROM file_operation_audit WHERE plan_id=? ORDER BY id", (plan_id,))
    return [
        {"id": r["id"], "step_id": r["step_id"], "event": r["event"],
         "detail": db.json_load(r["detail_json"], {}), "created_at": r["created_at"]}
        for r in rows
    ]


# ---------------------------------------------------------------------------
# VERIFY (P5-11-3)
# ---------------------------------------------------------------------------

class StepVerifyFailed(RuntimeError):
    """The step ran but its result does not check out; the step is rolled back."""


def _verify_step(done: dict[str, Any]) -> list[dict[str, Any]]:
    """Check a moved file; returns the checks, or raises StepVerifyFailed naming the failed ones.

    verify_file(deep=False) at the new path, then: destination exists, source absent, size
    equal to the planned size, media_files.path is the destination, and every media_files
    row of the asset still resolves to a file inside a root.
    """
    step, src, dest = done["step"], done["src"], done["dest"]
    checks: list[dict[str, Any]] = []
    result = fileverify.verify_file(step["file_id"], deep=False)
    # exists/size/mtime/fingerprint against the row. The container probe is left out: a
    # rename cannot damage a container, and an unprobeable file must stay movable.
    bad = [c["name"] for c in (result or {}).get("checks", [{"name": "row"}])
           if c.get("ok") is False and c["name"] != "container"]
    checks.append({"name": "verify_file", "ok": result is not None and not bad,
                   "state": (result or {}).get("state"), "failed": bad})
    checks.append({"name": "dest_exists", "ok": fileverify.is_file(dest)})
    checks.append({"name": "source_absent", "ok": not (src.exists() or src.is_symlink())})
    try:
        size = dest.stat().st_size
    except OSError:
        size = None
    checks.append({"name": "size", "ok": size == done["size"], "expected": done["size"], "actual": size})
    row = db.one("SELECT path,asset_id FROM media_files WHERE id=?", (step["file_id"],))
    checks.append({"name": "db_path", "ok": row is not None and row["path"] == str(dest),
                   "actual": row["path"] if row else None})
    unresolved = []
    for f in db.all("SELECT id,path FROM media_files WHERE asset_id=?", (done["file"]["asset_id"],)):
        found = fileverify.resolve_in_root(Path(f["path"]))
        if found is None or not fileverify.is_file(found[1]):
            unresolved.append(f["id"])
    checks.append({"name": "asset_files_resolve", "ok": not unresolved, "unresolved": unresolved})
    failed = [c["name"] for c in checks if not c["ok"]]
    if failed:
        raise StepVerifyFailed(f"Verification failed after the move: {', '.join(failed)}")
    return checks


# ---------------------------------------------------------------------------
# Step execution and rollback
# ---------------------------------------------------------------------------

def _rollback_step(done: dict[str, Any], plan_id: str) -> str | None:
    """Reverse one done step: file back, database row back, created folders removed.

    Returns None, or the error that left it unreversed (step marked failed).
    """
    step, src, dest = done["step"], done["src"], done["dest"]
    try:
        if done["moved"]:
            _step_unmove(src, dest)
    except OSError as exc:
        log.error("Plan %s: could not move %s back to %s: %s", plan_id, dest, src, exc)
        _set_step_status(step["id"], "failed")
        _audit(plan_id, step["id"], "failed", phase="rollback", error=str(exc))
        return f"the file could not be moved back: {exc}"
    try:
        if done["db_updated"]:
            missing_now = db.one("SELECT missing FROM media_files WHERE id=?", (step["file_id"],))
            _step_db_restore(step, done["snapshot"], dest)
            if missing_now and missing_now["missing"] != done["snapshot"]["missing"]:
                from . import repair  # late, as fileverify does: verify_file flipped missing, so the asset status too
                repair.sync_asset_status()
        else:
            _set_step_status(step["id"], "rolled_back")
    except Exception as exc:  # the file is back but the row still points at the destination
        log.error("Plan %s: could not restore the database row of %s: %s", plan_id, step["file_id"], exc)
        _set_step_status(step["id"], "failed")
        _audit(plan_id, step["id"], "failed", phase="rollback", error=str(exc))
        return f"the database row could not be restored: {exc}"
    _step_rmdirs(done["created"])
    _audit(plan_id, step["id"], "rolled_back", source=str(src), dest=str(dest))
    return None


def _execute_step(step: dict[str, Any], plan_id: str, done_steps: list[dict[str, Any]]) -> tuple[str, str | None]:
    """Run, then verify, one step; returns (step status, error). Filesystem first, database second.

    A step that changed something is appended to *done_steps* before its first change, so
    the caller's rollback reverses exactly what happened.
    """
    _audit(plan_id, step["id"], "start", op=step["op"], source=step["source_path"], dest=step["dest_path"])
    try:
        ctx = _check_preconditions(step)
    except (StepRefused, OSError) as exc:
        _set_step_status(step["id"], "failed")
        _audit(plan_id, step["id"], "failed", phase="preconditions", error=str(exc))
        return "failed", str(exc)
    src, dest, root_real = ctx["src"], ctx["dest"], ctx["dest_root"]
    created: list[Path] = []
    try:
        created = _step_mkdir(root_real, dest.parent)
        _step_move(src, dest)
    except (StepRefused, OSError) as exc:
        _step_rmdirs(created)
        _set_step_status(step["id"], "failed")
        _audit(plan_id, step["id"], "failed", phase="move", error=str(exc))
        return "failed", str(exc)
    asset = db.one("SELECT work_id FROM media_assets WHERE id=?", (ctx["file"]["asset_id"],))
    done = {"step": step, "src": src, "dest": dest, "created": created,
            "file": {**dict(ctx["file"]), "work_id": asset["work_id"] if asset else None},
            "snapshot": dict(ctx["file"]), "size": db.json_load(step["expected_json"], {}).get("size"),
            "moved": True, "db_updated": False}
    done_steps.append(done)
    try:
        _step_db_update_path(step, dest, root_real)
        done["db_updated"] = True
        checks = _verify_step(done)
    except Exception as exc:  # a database or verify failure: the caller rolls this step back
        phase = "verify" if isinstance(exc, StepVerifyFailed) else "database"
        _audit(plan_id, step["id"], "failed", phase=phase, error=str(exc))
        return "failed", f"{'Verification' if phase == 'verify' else 'Database update'} failed: {exc}"
    _audit(plan_id, step["id"], "done", checks=checks)
    return "done", None


def execute_plan(plan_id: str, user: dict[str, Any] | None) -> dict[str, Any]:
    """Claim a previewed plan and run its steps in order; stops at the first step that fails.

    A failure after any change (a later step's, or a database or verify failure) rolls back
    every done step in reverse order: the plan is then ``rolled_back``, or ``failed`` if a
    step could not be reversed. Raises PlanNotFound (404) or PlanConflict (409: not
    previewed, already executing or executed, expired, refused, or another plan running).
    Returns the plan with ``error``.
    """
    with _EXECUTOR_LOCK:
        _claim(plan_id)
        final, error = "failed", "Execution was interrupted"
        done_steps: list[dict[str, Any]] = []
        try:
            steps = db.all("SELECT * FROM file_operation_steps WHERE plan_id=? ORDER BY ord", (plan_id,))
            final, error = "executed", None
            for step in steps:
                status, error = _execute_step(step, plan_id, done_steps)
                if status != "done":
                    final = "failed"
                    break
            if final != "executed" and done_steps:
                final, error = _rollback(done_steps, plan_id, error)
        except BaseException:
            final = "failed"
            if done_steps:
                final, error = _rollback(done_steps, plan_id, "Execution was interrupted")
            raise
        finally:
            with db.tx() as conn:
                conn.execute("UPDATE file_operation_plans SET status=?,updated_at=? WHERE id=?", (final, db.now(), plan_id))
        if final == "executed":
            for done in done_steps:
                db.add_history(
                    "file.moved", f"Moved {done['src']} -> {done['dest']}",
                    work_id=done["file"]["work_id"], asset_id=done["file"]["asset_id"],
                    data={"plan_id": plan_id, "step_id": done["step"]["id"], "by": (user or {}).get("id")},
                )
    out = get_plan(plan_id)
    out["error"] = error
    return out


def _rollback(done_steps: list[dict[str, Any]], plan_id: str, error: str | None) -> tuple[str, str]:
    """Reverse *done_steps* last first; returns (plan status, error)."""
    unreversed = []
    for done in reversed(done_steps):
        problem = _rollback_step(done, plan_id)
        if problem:
            unreversed.append(f"{done['step']['id']}: {problem}")
    if unreversed:
        return "failed", f"{error}; rollback incomplete ({'; '.join(unreversed)})"
    return "rolled_back", f"{error}; every completed step was reversed"
