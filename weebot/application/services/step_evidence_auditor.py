"""StepEvidenceAuditor — mechanical, environment-grounded step evidence check.

Extracted from VerifyingState._gate_artifact_verification (LongHorizon-Harness
enhancement E1 — see tasks/specs/longhorizon_harness_implementation_plan.md).
Was terminal (ran once, after every step was already COMPLETED, checking
existence rather than acceptance); now callable per-step, before completion.

Three gates, zero model calls:
  A. Files written by file/edit tools must still exist on disk.
  B. Test commands with failure markers in their output fail the step.
  C. image_gen outputs must not be undersized SVG placeholders.

All filesystem access goes through FileStoragePort (C1 in the plan — the
Application layer must not touch Path/open() directly).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from weebot.application.ports.file_storage_port import FileStoragePort
from weebot.application.ports.step_audit_port import StepAuditPort
from weebot.application.services.tool_guards import SHELL_TOOLS
from weebot.domain.models.audit import (
    AuditDimension,
    AuditReport,
    AuditVerdict,
    Violation,
    ViolationSeverity,
)
from weebot.domain.models.event import ToolEvent
from weebot.domain.models.plan import Step

_log = logging.getLogger(__name__)

_WRITE_TOOLS = frozenset({"file_editor", "edit_file", "write_file", "create_file"})
_SHELL_TOOLS = SHELL_TOOLS
_TEST_KEYWORDS = ("pytest", "npm test", "jest", "cargo test", "go test", "python -m pytest")
# A nonzero count, or a runner's own summary wording ("0 failed" does not match).
_FAILURE_COUNT = re.compile(r"(?i)\b[1-9]\d* (?:failed|failing|errors?)\b|\btest failed\b")
# Lines that mark a failure even when a pipe cut the counts off and hid the exit status.
_FAILURE_LINE = re.compile(
    r"(?m)^(?:FAIL(?:ED)?\b|--- FAIL|npm (?:ERR!|error)|error(?:\[E\d+\])?:|INTERNALERROR"
    r"|ERROR: (?:file or directory|not found|usage)|ERROR \S+\.py)"
    r"|ERROR collecting |while loading conftest|=+ (?:FAILURES|ERRORS) =+|::\S+ (?:FAILED|ERROR)\b"
)
_IMAGE_TOOLS = frozenset({"image_gen", "image_generator", "generate_image"})
_IMAGE_QUALITY_MIN_BYTES = 10_000  # real photos are typically 50 KB+


class StepEvidenceAuditor(StepAuditPort):
    """Checks a step's ToolEvents against the real environment.

    Args:
        file_storage: Port for all filesystem access (never Path/open() directly).
    """

    def __init__(self, file_storage: FileStoragePort) -> None:
        self._files = file_storage

    async def audit_step(
        self, step: Step | None, events: Sequence[ToolEvent], session_id: str = ""
    ) -> AuditReport:
        violations: list[Violation] = []
        # Checks that could not run. FAIL OPEN — a step is not failed because a
        # path was unreadable — but not SILENTLY: three skips used to `continue`
        # and produce `AuditReport(verdict=PASS, score=1.0, violations=[])`,
        # byte-identical to an audit that ran every check and found nothing.
        # This gate is blocking at `executing.py`, so that identical PASS marked
        # the step COMPLETED.
        skipped: list[str] = []
        violations += await self._gate_written_files(events, skipped)
        violations += await self._gate_written_content(events, skipped)
        violations += self._gate_test_output(events)
        violations += await self._gate_image_quality(events, skipped)

        if skipped:
            _log.warning(
                "Step audit passed with %d check(s) skipped — the evidence was not "
                "fully verified: %s",
                len(skipped),
                "; ".join(skipped),
            )

        if not violations:
            return AuditReport(
                session_id=session_id,
                verdict=AuditVerdict.PASS,
                summary=(
                    "Evidence supports completion."
                    if not skipped
                    else f"Evidence supports completion; {len(skipped)} check(s) could not run."
                ),
                score=1.0,
                checks_skipped=skipped,
            )

        critical = sum(1 for v in violations if v.severity == ViolationSeverity.CRITICAL)
        verdict = AuditVerdict.FAIL if critical else AuditVerdict.CONDITIONAL
        return AuditReport(
            session_id=session_id,
            verdict=verdict,
            violations=violations,
            summary="; ".join(v.description for v in violations),
            score=0.0 if critical else 0.5,
            checks_skipped=skipped,
        )

    async def _gate_written_files(
        self, events: Sequence[ToolEvent], skipped: list[str]
    ) -> list[Violation]:
        """Gate A: files written by write tools must still exist on disk."""
        written_paths: list[str] = []
        for event in events:
            if event.tool_name not in _WRITE_TOOLS:
                continue
            args = event.function_args or {}
            path = args.get("path") or args.get("file_path") or args.get("target_file", "")
            if path:
                written_paths.append(str(path))

        violations: list[Violation] = []
        for p in written_paths:
            try:
                exists = await self._files.exists(p)
            except ValueError:
                # Out-of-root: a configuration fault, not a data fault. The
                # gate cannot inspect its subject, so it must not report a
                # clean bill of health — log loudly and count it.
                _log.warning(
                    "Step audit cannot inspect %r — outside FileStoragePort root %r",
                    p,
                    getattr(self._files, "_root", self._files),
                )
                violations.append(
                    Violation(
                        dimension=AuditDimension.INTEGRITY,
                        severity=ViolationSeverity.MEDIUM,
                        description=f"written file outside audit root, could not verify: {p}",
                        location=p,
                        recommendation="Check WORKSPACE_ROOT / FileStoragePort root_dir configuration.",
                    )
                )
                continue
            except OSError:
                # Genuinely malformed path — the agent's problem to have
                # already failed on, not the gate's. Skip without blocking,
                # but RECORD it: a PASS with skipped checks is not the same
                # claim as a PASS with none, and these were indistinguishable.
                _log.debug(
                    "Invalid path in step audit — skipping without blocking: %s", p, exc_info=True
                )
                skipped.append(f"file existence not checked (unreadable path): {p}")
                continue
            if not exists:
                violations.append(
                    Violation(
                        dimension=AuditDimension.COMPLETENESS,
                        severity=ViolationSeverity.HIGH,
                        description=f"written file missing on disk: {p}",
                        location=p,
                        recommendation="Re-write the file, or correct the claimed path.",
                    )
                )
        return violations

    async def _gate_written_content(
        self, events: Sequence[ToolEvent], skipped: list[str]
    ) -> list[Violation]:
        """Gate A2: a full-content write must still be what is on disk.

        Moved from the uncalled state_verifier (D4). Only the last full write of a
        path is compared, and not when a later partial edit (str_replace,
        insert) touched it; line endings do not count.
        """
        last_full: dict[str, str] = {}
        for event in events:
            if event.tool_name not in _WRITE_TOOLS:
                continue
            args = event.function_args or {}
            path = str(args.get("path") or args.get("file_path") or args.get("target_file", ""))
            if not path:
                continue
            text = args.get("file_text", args.get("content"))
            command = args.get("command", "create")
            if command in ("create", "write_large") and isinstance(text, str):
                last_full[path] = text
            else:
                last_full.pop(path, None)

        violations: list[Violation] = []
        for path, written in last_full.items():
            try:
                if not await self._files.exists(path):
                    continue  # Gate A reports a missing file
                on_disk = await self._files.read_text(path)
            except (ValueError, OSError):
                skipped.append(f"file content not checked (unreadable path): {path}")
                continue
            if on_disk.replace("\r\n", "\n") != written.replace("\r\n", "\n"):
                violations.append(
                    Violation(
                        dimension=AuditDimension.INTEGRITY,
                        severity=ViolationSeverity.MEDIUM,
                        description=f"written file content differs from what the step wrote: {path}",
                        location=path,
                        recommendation="Re-write the file, or say what changed it afterwards.",
                    )
                )
        return violations

    def _gate_test_output(self, events: Sequence[ToolEvent]) -> list[Violation]:
        """Gate B: the last run of each test command must not have failed.

        A run failed if the shell reported an error (nonzero exit) or its output
        counts or names a failure, which a pipe or ``|| true`` can hide behind exit 0.
        A later run of the same command supersedes the earlier ones.

        shortcut: a passing run that itself prints "2 errors" is still flagged;
        parse per-runner summaries if that shows up.
        """
        last_runs: dict[tuple[str, str], ToolEvent] = {}
        for event in events:
            if event.tool_name not in _SHELL_TOOLS or event.result is None:
                continue
            args = event.function_args or {}
            cmd = " ".join(str(args.get("command", "")).split())
            if not any(kw in cmd.lower() for kw in _TEST_KEYWORDS):
                continue
            last_runs[(cmd, str(args.get("working_dir") or ""))] = event

        for (cmd, _), event in last_runs.items():
            result = event.result or ""
            if (
                event.is_error
                or result.startswith("ERROR:")
                or _FAILURE_COUNT.search(result)
                or _FAILURE_LINE.search(result)
            ):
                return [
                    Violation(
                        dimension=AuditDimension.ACCURACY,
                        severity=ViolationSeverity.CRITICAL,
                        description="test run reported failure",
                        location=cmd[:80],
                        recommendation="Fix the failing test(s) before marking this step complete.",
                    )
                ]
        return []

    async def _gate_image_quality(
        self, events: Sequence[ToolEvent], skipped: list[str]
    ) -> list[Violation]:
        """Gate C: image_gen outputs must not be undersized SVG placeholders."""
        violations: list[Violation] = []
        for event in events:
            if event.tool_name not in _IMAGE_TOOLS:
                continue

            result_text = (event.result or "").lower()
            if "svg fallback" in result_text or "placeholder" in result_text:
                violations.append(
                    Violation(
                        dimension=AuditDimension.COMPLETENESS,
                        severity=ViolationSeverity.MEDIUM,
                        description="image_gen returned an SVG fallback, not a real photo",
                        recommendation="Use search_images for stock photos.",
                    )
                )
                continue

            out_path = (event.function_args or {}).get("output_path", "")
            if not out_path:
                skipped.append("image quality not checked (no output_path on the tool call)")
                continue

            # `size()` had no guard at all: `LocalFileStorageAdapter._resolve`
            # raises ValueError on a traversal, and it propagated out of
            # `audit_step` — a gate taking down the flow, which is neither
            # open nor closed.
            try:
                fsize = await self._files.size(out_path)
            except (OSError, ValueError):
                skipped.append(f"image quality not checked (size unavailable): {out_path}")
                continue
            if fsize is None:
                skipped.append(f"image quality not checked (size unknown): {out_path}")
                continue
            if not (0 < fsize < _IMAGE_QUALITY_MIN_BYTES):
                continue

            try:
                head = (await self._files.read_text(out_path))[:200]
            except (OSError, ValueError, UnicodeDecodeError):
                skipped.append(f"image quality not checked (unreadable): {out_path}")
                continue
            if "<?xml" in head or "<svg" in head[:100]:
                violations.append(
                    Violation(
                        dimension=AuditDimension.COMPLETENESS,
                        severity=ViolationSeverity.MEDIUM,
                        description=f"{out_path} is {fsize} bytes with SVG markup — likely a placeholder disguise",
                        location=out_path,
                        recommendation="Regenerate with search_images or a real image_gen call.",
                    )
                )
        return violations
