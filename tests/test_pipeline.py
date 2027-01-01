from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from sorter.hopper import HopperRecord, append_hopper_record, default_manifest_path
from sorter.pipeline import (
    APPROVAL_FILENAME,
    JOURNAL_FILENAME,
    PLAN_FILENAME,
    ROLLBACK_FILENAME,
    VERIFY_FILENAME,
    ApprovalError,
    ApplyError,
    PipelineError,
    PlanError,
    RemoteFile,
    RollbackError,
    append_journal_event,
    apply_plan,
    approve_plan,
    build_plan,
    check_approval,
    compute_plan_id,
    load_approval,
    load_plan,
    read_journal,
    rollback_plan,
    validate_plan,
    verify_plan,
    write_plan,
)

HEX_ZERO = "0" * 64


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeBackend:
    """In-memory storage backend for pipeline tests."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = {path: bytes(data) for path, data in (files or {}).items()}
        self.fail_copy_on: set[str] = set()
        self.fail_delete_on: set[str] = set()
        self.corrupt_copy: dict[str, bytes] = {}
        self.copy_calls: list[tuple[str, str]] = []
        self.delete_calls: list[str] = []

    def list(self, root: str) -> list[RemoteFile]:
        prefix = root.rstrip("/") + "/" if root else ""
        result: list[RemoteFile] = []
        for path in sorted(self.files):
            if prefix and not path.startswith(prefix):
                continue
            data = self.files[path]
            result.append(RemoteFile(path, len(data), sha256_bytes(data)))
        return result

    def stat(self, path: str) -> RemoteFile | None:
        data = self.files.get(path)
        if data is None:
            return None
        return RemoteFile(path, len(data), sha256_bytes(data))

    def hash(self, path: str) -> str | None:
        data = self.files.get(path)
        return None if data is None else sha256_bytes(data)

    def copy_to_new(self, source_path: str, target_path: str) -> None:
        if target_path in self.files:
            raise RuntimeError("target exists")
        if source_path not in self.files:
            raise RuntimeError("source missing")
        if target_path in self.fail_copy_on:
            raise RuntimeError("simulated copy failure")
        self.copy_calls.append((source_path, target_path))
        self.files[target_path] = self.corrupt_copy.get(
            target_path, self.files[source_path]
        )

    def delete_output(self, target_path: str) -> None:
        if target_path in self.fail_delete_on:
            raise RuntimeError("simulated delete failure")
        self.delete_calls.append(target_path)
        self.files.pop(target_path, None)


class PipelineTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.hopper = self.base / "hopper"
        self.hopper.mkdir()
        self.manifest = default_manifest_path(self.hopper)
        self.remote = "gdrive:src"
        self.remote_files = {
            "a.py": b"print('a')\n",
            "pkg/b.py": b"print('b')\n",
        }
        self.backend = FakeBackend(self.remote_files)
        self.job = self.base / "jobs" / "001-sort"
        self.plan_path = self.job / PLAN_FILENAME
        self.approval_path = self.job / APPROVAL_FILENAME
        self.journal_path = self.job / JOURNAL_FILENAME
        self.verify_path = self.job / VERIFY_FILENAME
        self.rollback_path = self.job / ROLLBACK_FILENAME

    def _add_hopper_file(
        self, path: str, data: bytes, *, record: bool = True
    ) -> None:
        dest = self.hopper / Path(*path.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if record:
            append_hopper_record(
                self.manifest,
                HopperRecord(self.remote, path, len(data), sha256_bytes(data)),
            )

    def _write_files(self, files: dict[str, bytes] | None = None) -> None:
        for path, data in (files or self.remote_files).items():
            self._add_hopper_file(path, data)

    def _make_approved_job(
        self,
        job_id: str = "job-001",
        *,
        job_dir: Path | None = None,
        free_bytes: int = 10**6,
    ) -> dict[str, object]:
        job = job_dir or self.job
        plan = build_plan(self.remote, self.hopper, self.manifest, job_id)
        write_plan(job, plan)
        approve_plan(
            job,
            str(plan["plan_id"]),
            free_bytes=free_bytes,
            approved_at="2026-01-01T00:00:00+00:00",
        )
        return plan

    def _job_path(self, job_dir: Path, name: str) -> Path:
        return job_dir / name

    def test_plan_id_is_deterministic_and_lists_additive_operations(self) -> None:
        self._write_files()
        plan1 = build_plan(self.remote, self.hopper, self.manifest, "job-001")
        plan2 = build_plan(self.remote, self.hopper, self.manifest, "job-001")
        self.assertEqual(plan1, plan2)
        body = {key: value for key, value in plan1.items() if key != "plan_id"}
        self.assertEqual(plan1["plan_id"], compute_plan_id(body))
        self.assertEqual(
            plan1["policy"],
            {"additive_only": True, "overwrite": False, "delete": False},
        )
        operations = plan1["operations"]
        self.assertEqual(
            [item["source_path"] for item in operations], ["a.py", "pkg/b.py"]
        )
        self.assertEqual(
            [item["target_path"] for item in operations],
            ["_code-sorter/job-001/a.py", "_code-sorter/job-001/pkg/b.py"],
        )
        self.assertTrue(all(item["op"] == "copy_additive" for item in operations))
        total = sum(len(data) for data in self.remote_files.values())
        self.assertEqual(plan1["source_snapshot"]["total_bytes"], total)
        self.assertEqual(plan1["source_snapshot"]["file_count"], 2)

        self._add_hopper_file("c.py", b"c")
        plan3 = build_plan(self.remote, self.hopper, self.manifest, "job-001")
        self.assertNotEqual(plan1["plan_id"], plan3["plan_id"])

        plan4 = build_plan(self.remote, self.hopper, self.manifest, "job-002")
        self.assertNotEqual(plan3["plan_id"], plan4["plan_id"])
        self.assertEqual(
            plan4["operations"][0]["target_path"], "_code-sorter/job-002/a.py"
        )

    def test_plan_includes_repo_files_and_fails_on_unverified_files(self) -> None:
        self._add_hopper_file("repo/pyproject.toml", b"[project]\nname='x'\n")
        self._add_hopper_file("repo/app.py", b"print('app')\n")
        plan = build_plan(self.remote, self.hopper, self.manifest, "job-001")
        self.assertEqual(len(plan["repos"]), 1)
        repo = plan["repos"][0]
        self.assertEqual(repo["path"], "repo")
        self.assertEqual(
            [item["path"] for item in repo["files"]],
            ["repo/app.py", "repo/pyproject.toml"],
        )
        for item in repo["files"]:
            self.assertEqual(item["sha256"], sha256_bytes(
                (self.hopper / Path(*item["path"].split("/"))).read_bytes()
            ))

        self._add_hopper_file("repo/extra.py", b"x = 1\n", record=False)
        with self.assertRaises(PlanError) as caught:
            build_plan(self.remote, self.hopper, self.manifest, "job-001")
        self.assertIn("lacks a verified hopper record", str(caught.exception))

        (self.hopper / "repo" / "extra.py").unlink()
        (self.hopper / "repo" / "app.py").write_bytes(b"print('changed')\n")
        with self.assertRaises(PlanError) as caught:
            build_plan(self.remote, self.hopper, self.manifest, "job-001")
        self.assertIn("failed verification", str(caught.exception))

    def test_build_plan_refuses_write_area_and_excluded_records(self) -> None:
        self._add_hopper_file("_code-sorter/job-001/a.py", b"x")
        with self.assertRaises(PlanError) as caught:
            build_plan(self.remote, self.hopper, self.manifest, "job-001")
        self.assertIn("write area", str(caught.exception))

        self.manifest.unlink()
        (self.hopper / "_code-sorter" / "job-001" / "a.py").unlink()
        self._add_hopper_file(".env", b"secret")
        with self.assertRaises(PlanError) as caught:
            build_plan(self.remote, self.hopper, self.manifest, "job-001")
        self.assertIn("excluded", str(caught.exception))

    def test_write_plan_is_immutable_and_tampered_plan_is_rejected(self) -> None:
        self._write_files()
        plan = build_plan(self.remote, self.hopper, self.manifest, "job-001")
        path = write_plan(self.job, plan)
        self.assertTrue(path.is_file())
        self.assertEqual(load_plan(path), plan)
        with self.assertRaises(PlanError) as caught:
            write_plan(self.job, plan)
        self.assertIn("already exists", str(caught.exception))

        data = json.loads(path.read_text(encoding="utf-8"))
        data["operations"][0]["size"] += 1
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(PlanError) as caught:
            load_plan(path)
        self.assertIn("hash mismatch", str(caught.exception))

    def test_plan_validation_refuses_policy_changes_and_bad_targets(self) -> None:
        self._write_files()
        plan = build_plan(self.remote, self.hopper, self.manifest, "job-001")

        def rehash(candidate: dict) -> dict:
            body = {key: value for key, value in candidate.items() if key != "plan_id"}
            candidate = dict(candidate)
            candidate["plan_id"] = compute_plan_id(body)
            return candidate

        overwrite = json.loads(json.dumps(plan))
        overwrite["policy"]["overwrite"] = True
        with self.assertRaises(PlanError) as caught:
            validate_plan(rehash(overwrite))
        self.assertIn("policy", str(caught.exception))

        outside = json.loads(json.dumps(plan))
        outside["operations"][0]["target_path"] = "src/a.py"
        with self.assertRaises(PlanError) as caught:
            validate_plan(rehash(outside))
        self.assertIn("target must be", str(caught.exception))

        delete_op = json.loads(json.dumps(plan))
        delete_op["operations"][0]["op"] = "delete_source"
        with self.assertRaises(PlanError) as caught:
            validate_plan(rehash(delete_op))
        self.assertIn("copy_additive", str(caught.exception))

    def test_approval_requires_exact_plan_id_and_disk_space(self) -> None:
        self._write_files()
        plan = build_plan(self.remote, self.hopper, self.manifest, "job-001")
        write_plan(self.job, plan)
        total = plan["source_snapshot"]["total_bytes"]

        with self.assertRaises(ApprovalError) as caught:
            approve_plan(self.job, "f" * 64, free_bytes=10**6)
        self.assertIn("does not match", str(caught.exception))
        self.assertFalse(self.approval_path.exists())

        with self.assertRaises(ApprovalError) as caught:
            approve_plan(self.job, str(plan["plan_id"]), free_bytes=total - 1)
        self.assertIn("not enough free disk space", str(caught.exception))
        self.assertFalse(self.approval_path.exists())

        approval = approve_plan(
            self.job,
            str(plan["plan_id"]),
            free_bytes=total,
            approved_at="2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(approval["plan_id"], plan["plan_id"])
        self.assertEqual(approval["total_bytes"], total)
        self.assertEqual(approval["file_count"], 2)
        self.assertEqual(approval["disk_free_bytes"], total)
        loaded = load_approval(self.approval_path)
        check_approval(plan, loaded)

        with self.assertRaises(ApprovalError):
            approve_plan(self.job, str(plan["plan_id"]), free_bytes=total)

        tampered = dict(loaded)
        tampered["total_bytes"] = total + 1
        with self.assertRaises(ApprovalError) as caught:
            check_approval(plan, tampered)
        self.assertIn("total_bytes", str(caught.exception))
        tampered = dict(loaded)
        tampered["plan_id"] = HEX_ZERO
        with self.assertRaises(ApprovalError):
            check_approval(plan, tampered)

    def test_apply_refuses_tampered_plan_or_approval(self) -> None:
        self._write_files()
        self._make_approved_job()
        approval_data = json.loads(self.approval_path.read_text(encoding="utf-8"))
        approval_data["plan_id"] = HEX_ZERO
        self.approval_path.write_text(json.dumps(approval_data), encoding="utf-8")
        with self.assertRaises(ApprovalError):
            apply_plan(
                self.plan_path, self.approval_path, self.journal_path, self.backend
            )
        self.assertEqual(self.backend.copy_calls, [])
        self.assertEqual(self.backend.files, self.remote_files)
        self.assertFalse(self.journal_path.exists())

        self.approval_path.write_text(json.dumps({
            "schema_version": 1,
            "plan_id": json.loads(self.plan_path.read_text(encoding="utf-8"))["plan_id"],
            "job_id": "job-001",
            "total_bytes": json.loads(self.plan_path.read_text(encoding="utf-8"))["source_snapshot"]["total_bytes"],
            "file_count": 2,
            "disk_free_bytes": 10**6,
            "approved_at": "2026-01-01T00:00:00+00:00",
        }), encoding="utf-8")
        plan_data = json.loads(self.plan_path.read_text(encoding="utf-8"))
        plan_data["operations"][0]["size"] += 1
        self.plan_path.write_text(json.dumps(plan_data), encoding="utf-8")
        with self.assertRaises(PlanError) as caught:
            apply_plan(
                self.plan_path, self.approval_path, self.journal_path, self.backend
            )
        self.assertIn("hash mismatch", str(caught.exception))
        self.assertEqual(self.backend.copy_calls, [])
        self.assertFalse(self.journal_path.exists())

    def test_apply_refuses_changed_or_missing_source_before_copy(self) -> None:
        self._write_files()
        self._make_approved_job()
        self.backend.files["a.py"] = b"print('A')\n"
        with self.assertRaises(ApplyError) as caught:
            apply_plan(
                self.plan_path, self.approval_path, self.journal_path, self.backend
            )
        self.assertIn("source hash changed", str(caught.exception))
        self.assertEqual(self.backend.copy_calls, [])
        self.assertFalse(self.journal_path.exists())

        self.backend.files["a.py"] = self.remote_files["a.py"]
        del self.backend.files["pkg/b.py"]
        with self.assertRaises(ApplyError) as caught:
            apply_plan(
                self.plan_path, self.approval_path, self.journal_path, self.backend
            )
        self.assertIn("source is missing", str(caught.exception))
        self.assertEqual(self.backend.copy_calls, [])
        self.assertFalse(self.journal_path.exists())

    def test_apply_copies_additively_and_journals_each_step(self) -> None:
        self._write_files()
        plan = self._make_approved_job()
        completed = apply_plan(
            self.plan_path, self.approval_path, self.journal_path, self.backend
        )
        self.assertEqual(
            [item["source_path"] for item in completed], ["a.py", "pkg/b.py"]
        )
        for source, data in self.remote_files.items():
            target = f"_code-sorter/job-001/{source}"
            self.assertEqual(self.backend.files[target], data)
            self.assertEqual(self.backend.files[source], data)
        self.assertEqual(self.backend.delete_calls, [])

        events = read_journal(self.journal_path)
        self.assertEqual(
            [event["event"] for event in events],
            ["started", "finished", "started", "finished"],
        )
        self.assertTrue(all(event["plan_id"] == plan["plan_id"] for event in events))
        self.assertEqual(
            [event["target_path"] for event in events if event["event"] == "finished"],
            [
                "_code-sorter/job-001/a.py",
                "_code-sorter/job-001/pkg/b.py",
            ],
        )

    def test_apply_refuses_existing_target_and_reapply(self) -> None:
        self._write_files()
        self._make_approved_job()
        apply_plan(
            self.plan_path, self.approval_path, self.journal_path, self.backend
        )
        copies_before = list(self.backend.copy_calls)
        with self.assertRaises(ApplyError) as caught:
            apply_plan(
                self.plan_path, self.approval_path, self.journal_path, self.backend
            )
        self.assertIn("refusing to overwrite", str(caught.exception))
        self.assertEqual(self.backend.copy_calls, copies_before)
        events = read_journal(self.journal_path)
        self.assertEqual(events[-1]["event"], "refused")
        self.assertEqual(events[-1]["reason"], "target_exists")

    def test_apply_stops_on_partial_failure_and_rollback_cleans_up(
        self,
    ) -> None:
        self._write_files()
        plan = self._make_approved_job()
        second_target = plan["operations"][1]["target_path"]
        self.backend.fail_copy_on.add(second_target)
        with self.assertRaises(ApplyError) as caught:
            apply_plan(
                self.plan_path, self.approval_path, self.journal_path, self.backend
            )
        self.assertIn("simulated copy failure", str(caught.exception))
        first_target = "_code-sorter/job-001/a.py"
        self.assertIn(first_target, self.backend.files)
        self.assertNotIn(second_target, self.backend.files)
        events = read_journal(self.journal_path)
        self.assertEqual(
            [event["event"] for event in events],
            ["started", "finished", "started", "failed"],
        )
        self.assertIn("simulated copy failure", str(events[-1]["error"]))

        report = verify_plan(
            self.plan_path, self.journal_path, self.verify_path, self.backend
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["complete"])
        self.assertFalse(report["checks"]["journal_finished"])
        self.assertFalse(report["checks"]["targets_present"])
        self.assertEqual(report["missing"], [second_target])
        self.assertEqual(report["not_finished"], [second_target])

        rollback = rollback_plan(
            self.plan_path, self.journal_path, self.rollback_path, self.backend
        )
        self.assertTrue(rollback["ok"])
        self.assertEqual(rollback["removed"], [first_target])
        self.assertNotIn(first_target, self.backend.files)
        for source, data in self.remote_files.items():
            self.assertEqual(self.backend.files[source], data)

    def test_verify_checks_outputs_independently(self) -> None:
        self._write_files()
        plan = self._make_approved_job()
        apply_plan(
            self.plan_path, self.approval_path, self.journal_path, self.backend
        )
        report = verify_plan(
            self.plan_path, self.journal_path, self.verify_path, self.backend
        )
        self.assertTrue(report["ok"])
        self.assertTrue(report["complete"])
        self.assertEqual(report["plan_id"], plan["plan_id"])
        self.assertTrue(all(report["checks"].values()))
        self.assertEqual(report["counts"]["planned"], 2)
        self.assertTrue(self.verify_path.is_file())
        stored = json.loads(self.verify_path.read_text(encoding="utf-8"))
        self.assertEqual(stored, report)

        target = "_code-sorter/job-001/a.py"
        original = self.backend.files[target]
        self.backend.files[target] = b"X" * len(original)
        report = verify_plan(
            self.plan_path, self.journal_path, self.verify_path, self.backend
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["complete"])
        self.assertFalse(report["checks"]["target_sha256"])
        self.assertEqual(report["mismatched"][0]["path"], target)
        self.assertEqual(report["mismatched"][0]["actual_sha256"], sha256_bytes(b"X" * len(original)))

        self.backend.files[target] = original
        self.backend.files["_code-sorter/job-001/stray.txt"] = b"stray"
        report = verify_plan(
            self.plan_path, self.journal_path, self.verify_path, self.backend
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["no_unexpected_outputs"])
        self.assertEqual(report["unexpected"], ["_code-sorter/job-001/stray.txt"])

        del self.backend.files["_code-sorter/job-001/stray.txt"]
        del self.backend.files["_code-sorter/job-001/pkg/b.py"]
        report = verify_plan(
            self.plan_path, self.journal_path, self.verify_path, self.backend
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["targets_present"])
        self.assertEqual(report["missing"], ["_code-sorter/job-001/pkg/b.py"])

        empty_journal = self.base / "empty-journal.jsonl"
        self.backend.files["_code-sorter/job-001/pkg/b.py"] = self.remote_files["pkg/b.py"]
        report = verify_plan(
            self.plan_path, empty_journal, self.verify_path, self.backend
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["journal_finished"])
        self.assertEqual(len(report["not_finished"]), 2)

    def test_rollback_removes_only_this_plan_outputs(self) -> None:
        self._write_files()
        plan1 = self._make_approved_job()
        job2 = self.base / "jobs" / "002-sort"
        plan2 = self._make_approved_job("job-002", job_dir=job2)
        apply_plan(
            self.plan_path, self.approval_path, self.journal_path, self.backend
        )
        apply_plan(
            job2 / PLAN_FILENAME,
            job2 / APPROVAL_FILENAME,
            self.journal_path,
            self.backend,
        )
        report = rollback_plan(
            self.plan_path, self.journal_path, self.rollback_path, self.backend
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["plan_id"], plan1["plan_id"])
        self.assertEqual(
            sorted(report["removed"]),
            ["_code-sorter/job-001/a.py", "_code-sorter/job-001/pkg/b.py"],
        )
        self.assertEqual(
            sorted(self.backend.delete_calls),
            ["_code-sorter/job-001/a.py", "_code-sorter/job-001/pkg/b.py"],
        )
        for source, data in self.remote_files.items():
            self.assertEqual(self.backend.files[source], data)
            self.assertEqual(
                self.backend.files[f"_code-sorter/job-002/{source}"], data
            )
        second_events = [
            event
            for event in read_journal(self.journal_path)
            if event["plan_id"] == plan2["plan_id"]
            and event["event"] == "rollback_removed"
        ]
        self.assertEqual(second_events, [])
        rollback_events = [
            event
            for event in read_journal(self.journal_path)
            if event["plan_id"] == plan1["plan_id"]
            and event["event"] == "rollback_removed"
        ]
        self.assertEqual(len(rollback_events), 2)

    def test_rollback_refuses_journal_targets_outside_the_plan(self) -> None:
        self._write_files()
        plan = self._make_approved_job()
        apply_plan(
            self.plan_path, self.approval_path, self.journal_path, self.backend
        )
        append_journal_event(
            self.journal_path,
            {
                "event": "finished",
                "plan_id": plan["plan_id"],
                "target_path": "a.py",
            },
        )
        with self.assertRaises(RollbackError) as caught:
            rollback_plan(
                self.plan_path, self.journal_path, self.rollback_path, self.backend
            )
        self.assertIn("not in this plan", str(caught.exception))
        self.assertEqual(self.backend.delete_calls, [])
        for source, data in self.remote_files.items():
            self.assertEqual(self.backend.files[source], data)
        self.assertFalse(self.rollback_path.exists())

    def test_rollback_failure_is_journaled_and_reported(self) -> None:
        self._write_files()
        self._make_approved_job()
        apply_plan(
            self.plan_path, self.approval_path, self.journal_path, self.backend
        )
        first_target = "_code-sorter/job-001/a.py"
        second_target = "_code-sorter/job-001/pkg/b.py"
        self.backend.fail_delete_on.add(first_target)
        with self.assertRaises(RollbackError) as caught:
            rollback_plan(
                self.plan_path, self.journal_path, self.rollback_path, self.backend
            )
        self.assertIn("rollback failed", str(caught.exception))
        report = json.loads(self.rollback_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertEqual(report["failed"][0]["path"], first_target)
        self.assertIn("simulated delete failure", report["failed"][0]["error"])
        self.assertIn(first_target, self.backend.files)
        self.assertIn(second_target, self.backend.files)
        events = read_journal(self.journal_path)
        self.assertEqual(events[-1]["event"], "rollback_failed")
        self.assertEqual(events[-1]["target_path"], first_target)

        self.backend.fail_delete_on.clear()
        report = rollback_plan(
            self.plan_path, self.journal_path, self.rollback_path, self.backend
        )
        self.assertTrue(report["ok"])
        self.assertEqual(sorted(report["removed"]), [first_target, second_target])
        self.assertNotIn(first_target, self.backend.files)
        self.assertNotIn(second_target, self.backend.files)

    def test_rollback_removes_leftover_from_failed_copy(self) -> None:
        self._write_files()
        plan = self._make_approved_job()
        first_target = "_code-sorter/job-001/a.py"
        second_target = "_code-sorter/job-001/pkg/b.py"
        bad = b"X" * len(self.remote_files["pkg/b.py"])
        self.assertNotEqual(bad, self.remote_files["pkg/b.py"])
        self.backend.corrupt_copy[second_target] = bad
        with self.assertRaises(ApplyError) as caught:
            apply_plan(
                self.plan_path, self.approval_path, self.journal_path, self.backend
            )
        self.assertIn(
            "copied output does not match the plan", str(caught.exception)
        )
        self.assertIn(first_target, self.backend.files)
        self.assertEqual(self.backend.files[second_target], bad)
        events = read_journal(self.journal_path)
        self.assertEqual(
            [event["event"] for event in events],
            ["started", "finished", "started", "failed"],
        )
        self.assertIn("does not match the plan", str(events[-1]["error"]))

        report = verify_plan(
            self.plan_path, self.journal_path, self.verify_path, self.backend
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["target_sha256"])
        self.assertEqual(report["mismatched"][0]["path"], second_target)

        rollback = rollback_plan(
            self.plan_path, self.journal_path, self.rollback_path, self.backend
        )
        self.assertTrue(rollback["ok"])
        self.assertEqual(
            sorted(rollback["removed"]), [first_target, second_target]
        )
        self.assertNotIn(first_target, self.backend.files)
        self.assertNotIn(second_target, self.backend.files)
        for source, data in self.remote_files.items():
            self.assertEqual(self.backend.files[source], data)
        self.assertEqual(plan["job_id"], "job-001")

    def test_rollback_removes_leftover_from_started_event(self) -> None:
        self._write_files()
        plan = self._make_approved_job()
        target = "_code-sorter/job-001/a.py"
        self.backend.files[target] = b"partial copy"
        append_journal_event(
            self.journal_path,
            {
                "event": "started",
                "plan_id": plan["plan_id"],
                "target_path": target,
            },
        )
        report = rollback_plan(
            self.plan_path, self.journal_path, self.rollback_path, self.backend
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["removed"], [target])
        self.assertNotIn(target, self.backend.files)
        self.assertEqual(self.backend.files["a.py"], self.remote_files["a.py"])

    def test_read_journal_ignores_partial_tail_and_rejects_corruption(self) -> None:
        journal = self.base / "journal.jsonl"
        append_journal_event(
            journal, {"event": "started", "plan_id": HEX_ZERO, "target_path": "x"}
        )
        with open(journal, "a", encoding="utf-8") as handle:
            handle.write('{"event": "fin')
        events = read_journal(journal)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "started")

        corrupt = self.base / "corrupt.jsonl"
        corrupt.write_text("not json\n", encoding="utf-8")
        with self.assertRaises(PipelineError) as caught:
            read_journal(corrupt)
        self.assertIn("malformed journal line", str(caught.exception))

        bad_event = self.base / "bad-event.jsonl"
        bad_event.write_text('{"event": "started"}\n', encoding="utf-8")
        with self.assertRaises(PipelineError) as caught:
            read_journal(bad_event)
        self.assertIn("not a valid event", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
