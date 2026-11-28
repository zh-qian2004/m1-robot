#!/usr/bin/env python3
"""Inventory and safely quarantine joint approach evidence sessions."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SESSIONS = ROOT / "dashboard" / "data" / "approach-calibration-sessions"


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def directory_stats(path):
    files = [item for item in Path(path).rglob("*") if item.is_file()]
    return len(files), sum(item.stat().st_size for item in files)


def load_manifest(path):
    manifest_path = Path(path) / "manifest.json"
    if not manifest_path.is_file() or manifest_path.stat().st_size > 5 * 1024 * 1024:
        return None, "manifest_missing_or_too_large"
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "manifest_invalid"
    if value.get("schema") != "m1-joint-approach-evidence/v1":
        return None, "schema_unknown"
    return value, None


def reference_documents(root):
    candidates = []
    for pattern in ("dashboard/data/*.json", "artifacts/**/approach-calibration*.json",
                    "artifacts/**/analysis-result.json"):
        candidates.extend(ROOT.glob(pattern))
    documents = []
    sessions_resolved = Path(root).resolve()
    for path in sorted(set(candidates)):
        try:
            resolved = path.resolve()
            if sessions_resolved in resolved.parents or path.stat().st_size > 10 * 1024 * 1024:
                continue
            documents.append((str(path.relative_to(ROOT)), path.read_text(encoding="utf-8")))
        except OSError:
            continue
    return documents


def inventory(root, now=None):
    root = Path(root).resolve()
    now = now or datetime.now(timezone.utc)
    references = reference_documents(root)
    sessions = []
    if not root.is_dir():
        return {"schema": "m1-approach-evidence-inventory/v1", "generated_at": now.isoformat(),
                "root": str(root), "sessions": [], "totals": {"sessions": 0, "files": 0, "bytes": 0}}
    for path in sorted(item for item in root.iterdir() if item.is_dir() and item.name != ".quarantine"):
        manifest, error = load_manifest(path)
        count, size = directory_stats(path)
        manifest_path = path / "manifest.json"
        created = (manifest or {}).get("created_at")
        if not created:
            created = datetime.fromtimestamp(manifest_path.stat().st_mtime if manifest_path.exists()
                                             else path.stat().st_mtime, timezone.utc).isoformat()
        try:
            created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            age_days = max(0, (now - created_dt.astimezone(timezone.utc)).total_seconds() / 86400)
        except (ValueError, TypeError):
            age_days = None
        governance = (manifest or {}).get("data_governance") or {}
        retention = governance.get("retention_days")
        if not isinstance(retention, int) or retention < 1:
            retention = 180 if (manifest or {}).get("completed") is True else 30
        refs = [name for name, text in references if path.name in text]
        sessions.append({"session_id": path.name, "path": str(path), "manifest_error": error,
                         "manifest_sha256": sha256(manifest_path) if manifest_path.is_file() else None,
                         "created_at": created, "age_days": round(age_days, 3) if age_days is not None else None,
                         "retention_days": retention, "completed": (manifest or {}).get("completed") is True,
                         "calibration_profile_generated": (manifest or {}).get("calibration_profile_generated") is True,
                         "contains_person_images": governance.get("contains_person_images", bool(list(path.glob("*.jpg")))),
                         "pcm_recorded": (manifest or {}).get("pcm_recorded"),
                         "reference_documents": refs, "file_count": count, "bytes": size})
    return {"schema": "m1-approach-evidence-inventory/v1", "generated_at": now.isoformat(),
            "root": str(root), "sessions": sessions,
            "totals": {"sessions": len(sessions), "files": sum(item["file_count"] for item in sessions),
                       "bytes": sum(item["bytes"] for item in sessions)}}


def cleanup_plan(result):
    entries = []
    for item in result["sessions"]:
        reasons = []
        eligible = True
        if item["manifest_error"]:
            eligible = False; reasons.append("unknown_or_invalid_manifest")
        if item["reference_documents"] or item["calibration_profile_generated"]:
            eligible = False; reasons.append("referenced_evidence")
        if item["age_days"] is None or item["age_days"] < item["retention_days"]:
            eligible = False; reasons.append("within_retention_period")
        if item["pcm_recorded"] is True:
            eligible = False; reasons.append("unexpected_pcm_requires_manual_review")
        entries.append({"session_id": item["session_id"], "source": item["path"],
                        "manifest_sha256": item["manifest_sha256"], "files": item["file_count"],
                        "bytes": item["bytes"], "eligible": eligible,
                        "reasons": reasons or ["retention_expired_unreferenced"]})
    return {"schema": "m1-approach-evidence-cleanup-plan/v1",
            "inventory_generated_at": result["generated_at"], "root": result["root"],
            "action": "move_to_quarantine_not_delete", "entries": entries}


def apply_plan(plan_path, root, confirmation):
    root = Path(root).resolve()
    plan_path = Path(plan_path).resolve()
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if plan.get("schema") != "m1-approach-evidence-cleanup-plan/v1" or Path(plan.get("root", "")).resolve() != root:
        raise ValueError("cleanup plan schema or root mismatch")
    if confirmation != "MOVE-ELIGIBLE-SESSIONS-TO-QUARANTINE":
        raise ValueError("exact --confirm phrase is required")
    quarantine = root / ".quarantine" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    moved = []
    for entry in plan.get("entries", []):
        if entry.get("eligible") is not True:
            continue
        source = Path(entry["source"]).resolve()
        if source.parent != root or source.name != entry.get("session_id"):
            raise ValueError("plan contains an out-of-root session")
        manifest = source / "manifest.json"
        if not manifest.is_file() or sha256(manifest) != entry.get("manifest_sha256"):
            raise ValueError(f"session changed after planning: {source.name}")
        quarantine.mkdir(parents=True, exist_ok=True)
        destination = quarantine / source.name
        if destination.exists():
            raise ValueError(f"quarantine destination exists: {destination}")
        shutil.move(str(source), str(destination))
        moved.append({"session_id": source.name, "from": str(source), "to": str(destination),
                      "files": entry["files"], "bytes": entry["bytes"]})
    report = {"schema": "m1-approach-evidence-cleanup-result/v1",
              "performed_at": datetime.now(timezone.utc).isoformat(), "recoverable": True,
              "quarantine": str(quarantine), "moved": moved}
    result_path = plan_path.with_name(plan_path.stem + "-result.json")
    result_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report, result_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="联合靠近证据的只读清单和显式隔离清理工具。")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("inventory", "plan"):
        command = sub.add_parser(name)
        command.add_argument("--sessions", type=Path, default=DEFAULT_SESSIONS)
        command.add_argument("--output", required=True, type=Path)
    apply = sub.add_parser("apply")
    apply.add_argument("--sessions", type=Path, default=DEFAULT_SESSIONS)
    apply.add_argument("--plan", required=True, type=Path)
    apply.add_argument("--confirm", required=True)
    args = parser.parse_args(argv)
    if args.command == "apply":
        result, output = apply_plan(args.plan, args.sessions, args.confirm)
    else:
        result = inventory(args.sessions)
        if args.command == "plan":
            result = cleanup_plan(result)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2,
                                          allow_nan=False) + "\n", encoding="utf-8")
        output = args.output
    print(json.dumps({"output": str(Path(output).resolve()),
                      "sessions": len(result.get("sessions", result.get("entries", result.get("moved", []))))},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
