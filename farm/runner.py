"""Child process: one STA thread owns all CATIA calls. The supervisor can interrupt it."""

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from . import VERSION
from .common import Reject, file_hash, load, require, write_json
from .plan import Plan


def run_part(app, job, folder, cfg):
    from .native import build, drawing, relocated
    from .geometry import compare

    started = time.monotonic()
    plan = Plan.model_validate(load(folder / "plan.json"))
    ref = folder / "reference.step"
    require(file_hash(ref) == job["ref_hash"], "reference_hash_mismatch")
    doc, tree = build(app, plan, ref, folder, cfg)
    built = time.monotonic()
    geometry = compare(ref, folder / "actual.step", cfg.get("tolerances"))
    if not geometry["passed"]:
        raise Reject("geometry_mismatch", json.dumps(geometry))
    checked = time.monotonic()
    sheet = drawing(app, doc, folder, plan, geometry, cfg)
    relocated(app, folder)
    write_json(
        folder / "check.json",
        dict(
            passed=True,
            reference_sha256=job["ref_hash"],
            tree=tree,
            geometry=geometry,
            drawing=sheet,
        ),
    )
    write_json(
        folder / "meta.json",
        dict(
            id=job["item"],
            dataset=job["dataset"],
            source=job["source"],
            license=job["license"],
            split=job["split"],
            input_sha256=job["input_hash"],
            worker=job["worker"],
            version=VERSION,
            completed_at=datetime.now(timezone.utc).isoformat(),
            build_contract=cfg.get("build_contract"),
            catia_release=cfg.get("catia_release"),
            native_environment=cfg.get("native_environment"),
            tolerance_profile=geometry["tolerances"],
            standard=cfg.get("standard", "iso"),
            third_angle=cfg.get("third_angle", False),
            build_seconds=built - started,
            reference_origin=job.get("reference_origin"),
            source_provenance=job.get("source_provenance", {}),
            check_seconds=checked - built,
            total_seconds=time.monotonic() - started,
        ),
    )


def license_unavailable(error, cfg):
    description = str(error).casefold()
    messages = cfg.get(
        "license_error_messages",
        [
            "no license available",
            "no license is available",
            "license server is unavailable",
            "cannot connect to license server",
        ],
    )
    return any(str(msg).strip() and str(msg).casefold() in description for msg in messages)


def runner(pipe, nonce, cfg):
    import pythoncom

    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    try:
        from .native import bind

        app = bind(nonce, cfg.get("startup_seconds", 100))
        # Acquire the required workbenches before the coordinator charges a job attempt.
        for kind in ("Part", "Drawing"):
            check = app.Documents.Add(kind)
            if kind == "Part":
                _ = check.Part.ShapeFactory
            else:
                check.Standard = {"iso": 1, "ansi": 0}[cfg.get("standard", "iso")]
                _ = check.Sheets.Item(1).Views.Count
            check.Close()
        require(int(app.Documents.Count) == 0, "preflight_document_leak")
        from .profile import build_contract

        cfg["build_contract"] = build_contract(cfg)
        pipe.send({"ready": True, "build_contract": cfg["build_contract"]})
        while True:
            request = pipe.recv()
            if request is None:
                break
            try:
                run_part(app, request[0], Path(request[1]), cfg)
                pipe.send({"ok": True})
            except Exception as e:
                pipe.send(
                    {
                        "ok": False,
                        "reason": "license_unavailable"
                        if license_unavailable(e, cfg)
                        else getattr(e, "reason", "native_failure"),
                        "detail": str(e)[:3500],
                        "retry": not isinstance(e, Reject),
                    }
                )
                break
    except (BrokenPipeError, EOFError):
        pass
    except Exception as e:
        pipe.send({"ready": False, "detail": str(e)[:3500]})
    finally:
        pipe.close()
        pythoncom.CoUninitialize()
