"""P48-ARCH-04: path identity across Execution, Debug Repair and Validation.

Provider-free.  ``lstrip("./")`` removed characters, so ``.env`` became
``env``, ``.github/x`` became ``github/x`` and ``../x`` or ``/x`` became
``x``.  Each case runs the real consumer: the observed-scope guard (alone and
through ``execute_step_loop``), the Debug Repair path helpers, the Validator's
source-operation contract, Plan acceptance with its APA, the Completion
mutation evidence and the task-text path extraction.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models import (
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskStatus,
)
from app.services.agents.agent_backends import get_backend_descriptor
from app.services.orchestration.error_handler import error_handler
from app.services.orchestration.phases import execution_debug_repair as debug_repair
from app.services.orchestration.phases.execution_loop import (
    _creation_authorized_files_from_structured_ops,
    execute_step_loop,
)
from app.services.orchestration.planning.repair_faithfulness import (
    extract_required_file_paths,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.prompt_templates import OrchestrationState
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation import validator as validator_module
from app.services.orchestration.validation.accepted_path_authority import (
    AcceptedPathAuthority,
    accepted_plan_identity,
)
from app.services.orchestration.validation.path_authority import (
    GrantClass,
    GrantProvenance,
    PathGrant,
    declare,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.validation.workspace_guard import (
    compute_workspace_checksum,
    detect_scope_violations,
)


def _authority(root: Path, grants, plan=None) -> AcceptedPathAuthority:
    built = []
    for path, grant_class in grants:
        target = root / path
        baseline = (
            hashlib.sha256(target.read_bytes()).hexdigest()
            if target.is_file()
            else None
        )
        built.append(
            PathGrant(
                path=declare(path),
                grant_class=grant_class,
                provenance=GrantProvenance.ACCEPTED_PLAN,
                baseline_content_hash=baseline,
            )
        )
    return AcceptedPathAuthority.create(
        accepted_plan_identity=accepted_plan_identity(plan or []),
        workspace_identity=str(root.resolve()),
        maximum_scope_digest="4" * 64,
        grants=tuple(built),
    )


def _write(root: Path, files, text: str) -> None:
    for name in files:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


# --- Finding A: observed scope ------------------------------------------------


@pytest.mark.parametrize(
    ("existing", "granted", "changed", "violations"),
    [
        # Authorized dotfile and dot-directory changes are not refused.
        ([".env.example"], [".env.example"], [".env.example"], []),
        (
            [".github/workflows/ci.yml"],
            [".github/workflows/ci.yml"],
            [".github/workflows/ci.yml"],
            [],
        ),
        # A grant on ``env`` does not cover ``.env``.
        ([".env", "env"], ["env"], [".env"], [".env"]),
        # Dotfile and non-dotfile in one workspace keep separate identities.
        (
            [".env.example", "env.example"],
            ["env.example"],
            [".env.example", "env.example"],
            [".env.example"],
        ),
        (
            [".env.example", "env.example"],
            [".env.example"],
            [".env.example", "env.example"],
            ["env.example"],
        ),
        # Existing enforcement and noise exclusions are unchanged.
        (
            ["src/a.py", "src/b.py"],
            ["src/a.py"],
            ["src/a.py", "src/b.py"],
            ["src/b.py"],
        ),
        (["src/a.py"], ["src/a.py"], ["src/a.py", "app.log", "yarn.lock"], []),
    ],
)
def test_observed_scope_uses_apa_identity(
    tmp_path, existing, granted, changed, violations
):
    _write(tmp_path, existing, "before\n")
    pre = compute_workspace_checksum(tmp_path)
    authority = _authority(
        tmp_path, [(path, GrantClass.EXISTING_MUTABLE) for path in granted]
    )
    _write(tmp_path, changed, "after\n")
    assert (
        detect_scope_violations(tmp_path, [], pre, accepted_path_authority=authority)
        == violations
    )


def test_observed_scope_compatibility_input_keeps_prefix_rule(tmp_path):
    _write(tmp_path, ["src/a.py", ".env"], "before\n")
    pre = compute_workspace_checksum(tmp_path)
    _write(tmp_path, ["src/a.py", "src/b.py", ".env"], "after\n")
    assert detect_scope_violations(tmp_path, ["./src/a.py", "env"], pre) == [
        ".env",
        "src/b.py",
    ]


class _WritingRuntime:
    backend_descriptor = get_backend_descriptor("local_openclaw")

    def __init__(self, project_dir: Path, written: str):
        self.project_dir = project_dir
        self.written = written

    async def execute_task(self, prompt, timeout_seconds=None, **kwargs):
        _write(self.project_dir, [self.written], "written = True\n")
        return {
            "status": "success",
            "output": f"runtime wrote {self.written}",
            "files_changed": [self.written],
        }

    def reports_context_overflow(self, result):
        return False

    def get_backend_metadata(self):
        return {"backend": "provider-free-test", "model_family": "test"}


def _run_loop(db, tmp_path, *, granted: str, written: str) -> dict:
    project_dir = tmp_path / "loop-workspace"
    project_dir.mkdir()
    project = Project(name="P48-ARCH-04 loop", workspace_path=str(project_dir))
    db.add(project)
    db.flush()
    session = SessionModel(
        project_id=project.id,
        name="P48-ARCH-04 session",
        status="running",
        is_active=True,
        execution_mode="manual",
    )
    task = Task(
        project_id=project.id,
        title="scope identity",
        description="scope identity",
        status=TaskStatus.RUNNING.value,
        task_subfolder="scope-identity",
    )
    db.add_all([session, task])
    db.flush()
    link = SessionTask(
        session_id=session.id, task_id=task.id, status=TaskStatus.RUNNING
    )
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.RUNNING,
    )
    db.add_all([link, execution])
    db.flush()
    step = {
        "step_number": 1,
        "description": "Run the execution runtime",
        "commands": ["custom-test-command"],
        "verification": "",
        "rollback": None,
        "expected_files": [],
        "ops": [],
    }
    state = OrchestrationState(
        session_id=str(session.id),
        task_description="Run the execution runtime",
        project_name=project.name,
        project_context="",
        task_id=task.id,
        plan=[step],
        reasoning_artifact={
            "intent": "run execution",
            "workspace_facts": [f"project_dir={project_dir}"],
            "planned_actions": ["run runtime"],
            "verification_plan": ["observe runtime output"],
        },
    )
    state._project_dir_override = str(project_dir)
    authority = _authority(
        project_dir, [(granted, GrantClass.CREATION_AUTHORIZED)], plan=state.plan
    )
    db.add(
        TaskCheckpoint(
            session_id=session.id,
            task_id=task.id,
            checkpoint_type="validation_plan",
            description="plan:accepted",
            state_snapshot=json.dumps(
                {
                    "stage": "plan",
                    "status": "accepted",
                    "details": {"accepted_path_authority": authority.to_dict()},
                }
            ),
        )
    )
    db.commit()
    ctx = OrchestrationRunContext(
        db=db,
        session=session,
        project=project,
        task=task,
        session_task_link=link,
        session_id=session.id,
        task_id=task.id,
        prompt="Run the execution runtime",
        timeout_seconds=30,
        execution_profile="test_only",
        validation_profile="verification",
        runs_in_canonical_baseline=False,
        orchestration_state=state,
        runtime_service=_WritingRuntime(project_dir, written),
        task_service=SimpleNamespace(),
        logger=logging.getLogger("p48-arch04-scope-test"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=error_handler,
        task_execution_id=execution.id,
        restore_workspace_snapshot_if_needed=lambda reason: None,
    )
    return execute_step_loop(
        ctx=ctx,
        extract_structured_text=lambda value: (
            str(value.get("output", value)) if isinstance(value, dict) else str(value)
        ),
        normalize_step=lambda raw_step, project_dir, logger_obj, step_number: dict(
            raw_step
        ),
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )


def test_execution_loop_refuses_dotfile_outside_similar_grant(db_session, tmp_path):
    result = _run_loop(db_session, tmp_path, granted="env", written=".env")
    assert result["reason"] == "execution_observed_scope_violation"
    assert result["observed_scope_violations"] == [".env"]


def test_execution_loop_admits_authorized_dot_directory_write(db_session, tmp_path):
    result = _run_loop(
        db_session,
        tmp_path,
        granted=".github/workflows/ci.yml",
        written=".github/workflows/ci.yml",
    )
    assert result.get("reason") != "execution_observed_scope_violation"
    assert not result.get("observed_scope_violations")


def test_created_files_record_dot_directory_creation(tmp_path):
    path = ".github/workflows/new.yml"
    authority = _authority(tmp_path, [(path, GrantClass.CREATION_AUTHORIZED)])
    ops = [{"op": "write_file", "path": path, "content": "x\n"}]
    assert _creation_authorized_files_from_structured_ops(ops, [path], authority) == [
        path
    ]


# --- Finding B: Debug Repair path identity ------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("src/x.py", "src/x.py"),
        ("./x.py", "x.py"),
        ("././src/x.py", "src/x.py"),
        (".env", ".env"),
        (".github/x.yml", ".github/x.yml"),
        ("../x.py", None),
        ("/x.py", None),
        ("src/../x.py", None),
        ("./", None),
        ("", None),
    ],
)
def test_debug_repair_op_path_validates_before_identity(raw, expected):
    assert debug_repair._safe_relative_op_path(raw) == expected


def test_debug_repair_stale_check_refuses_invalid_path_not_its_namesake(tmp_path):
    (tmp_path / "x.py").write_text("A = 1\n", encoding="utf-8")
    issues = debug_repair._bounded_debug_repair_stale_replace_issues(
        [
            {
                "op": "replace_in_file",
                "path": "../x.py",
                "old": "A = 1",
                "new": "A = 2",
            },
            {"op": "replace_in_file", "path": "/x.py", "old": "A = 1", "new": "A = 2"},
            {"op": "replace_in_file", "path": "./x.py", "old": "A = 1", "new": "A = 2"},
        ],
        tmp_path,
    )
    assert [(issue["index"], issue["reason"]) for issue in issues] == [
        (0, "invalid_path"),
        (1, "invalid_path"),
    ]


def test_debug_repair_guard_and_feedback_paths_keep_identity():
    debug_data = {
        "ops": [
            {"op": "write_file", "path": "/abs/escape.py", "content": ""},
            {"op": "write_file", "path": "../x.py", "content": ""},
            {"op": "write_file", "path": ".github/x.yml", "content": ""},
            {"op": "write_file", "path": "./src/a.py", "content": ""},
        ]
    }
    assert debug_repair.bounded_debug_repair_correction_guard_paths(debug_data, []) == [
        ".github/x.yml",
        "src/a.py",
    ]
    assert debug_repair._bounded_debug_repair_output_observability("", debug_data)[
        "repair_output_changed_paths"
    ] == [".github/x.yml", "src/a.py"]


# --- Finding C and Plan admission: Validator identity -------------------------


def _accepted_plan(root: Path, plan, prompt: str):
    materialization = materialize_planner_source_context(
        root,
        task_description=prompt,
        expected_paths=validator_module._plan_target_paths(plan),
        creation_authorized_paths=validator_module._plan_creation_authorized_paths(
            plan
        ),
    )
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=prompt,
        execution_profile="implementation",
        project_dir=root,
        title="P48-ARCH-04",
        source_materialization=materialization,
    )
    return materialization, verdict


def _ci_plan(path: str) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": f"Write {path}",
            "commands": ["python3 -m pytest -q tests/test_ci.py"],
            "verification": "python3 -m pytest -q tests/test_ci.py",
            "rollback": None,
            "expected_files": [path],
            "ops": [{"op": "write_file", "path": path, "content": "name: ci2\n"}],
        }
    ]


def test_dot_directory_edit_is_existing_mutation_of_that_path(tmp_path):
    _write(tmp_path, [".github/workflows/ci.yml"], "name: ci\n")
    _write(tmp_path, ["tests/test_ci.py"], "def test_ci():\n    assert True\n")
    path = ".github/workflows/ci.yml"
    materialization, verdict = _accepted_plan(
        tmp_path, _ci_plan(path), f"Update {path} so the workflow name is ci2."
    )

    # Task text, Plan and lookup agree on one record; no ``github/`` twin.
    assert [record.relative_path for record in materialization.files] == [path]
    issues = validator_module._source_operation_contract_issues(
        _ci_plan(path),
        task_text=f"Update {path}",
        project_dir=tmp_path,
        source_materialization=materialization,
    )
    assert issues["new_file_write_without_creation_authorization"] == []
    assert issues["source_materialization_unavailable"] == []

    assert verdict.status == "accepted", verdict.reasons
    authority = AcceptedPathAuthority.from_dict(
        verdict.details["accepted_path_authority"]
    )
    grant = authority.grant_for(declare(path))
    assert grant is not None
    assert grant.grant_class is GrantClass.EXISTING_MUTABLE
    assert grant.baseline_content_hash == hashlib.sha256(b"name: ci\n").hexdigest()
    assert authority.grant_for(declare("github/workflows/ci.yml")) is None


def test_dot_directory_creation_grants_that_path(tmp_path):
    _write(tmp_path, ["tests/test_ci.py"], "def test_ci():\n    assert True\n")
    path = ".github/workflows/new.yml"
    _, verdict = _accepted_plan(
        tmp_path, _ci_plan(path), f"Create {path} with workflow name ci2."
    )
    assert verdict.status == "accepted", verdict.reasons
    authority = AcceptedPathAuthority.from_dict(
        verdict.details["accepted_path_authority"]
    )
    assert [grant.path.value for grant in authority.grants] == [path]
    assert authority.grants[0].grant_class is GrantClass.CREATION_AUTHORIZED


def test_plan_path_sets_keep_dot_identity():
    plan = [
        {
            "step_number": 1,
            "expected_files": ["./.github/workflows/new.yml"],
            "ops": [
                {
                    "op": "write_file",
                    "path": ".github/workflows/new.yml",
                    "content": "x",
                }
            ],
        }
    ]
    assert validator_module._plan_target_paths(plan) == [".github/workflows/new.yml"]
    assert validator_module._plan_creation_authorized_paths(plan) == {
        ".github/workflows/new.yml"
    }
    assert ValidatorService._plan_declared_expected_files(plan) == {
        ".github/workflows/new.yml"
    }
    assert ValidatorService._plan_materialized_file_targets(plan) == {
        ".github/workflows/new.yml"
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Update .github/workflows/ci.yml now", [".github/workflows/ci.yml"]),
        ("(`.github/x.yml`)", [".github/x.yml"]),
        ("src/a.py and ./src/b.py", ["src/a.py", "src/b.py"]),
        ("pkg/__init__.py", ["pkg/__init__.py"]),
        # Unchanged: a dot inside a token is not a leading dot.
        ("x.github/a.py", ["github/a.py"]),
    ],
)
def test_task_text_paths_keep_leading_dot(text, expected):
    assert extract_required_file_paths(text) == expected


# --- Completion: filesystem checks --------------------------------------------


def test_completion_mutation_evidence_sees_dotfile(tmp_path):
    _write(tmp_path, [".env.example"], "A=1\n")
    evidence = ValidatorService._mutation_completion_evidence(
        project_dir=tmp_path,
        plan=[{"expected_files": [".env.example"]}],
        task_prompt="Replace the config value in .env.example",
        reported_changed_files=[".env.example"],
    )
    assert evidence["supported"] is True
    assert evidence["matched_reported_files"] == [".env.example"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (".env", ".env"),
        ("./a.py", "a.py"),
        ("b.py (deleted)", "b.py"),
        ("../x.py", ""),
        ("/x.py", ""),
    ],
)
def test_reported_changed_file_identity(raw, expected):
    assert ValidatorService._normalize_reported_changed_file(raw) == expected
