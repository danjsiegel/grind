from __future__ import annotations

from pathlib import Path

from grind.engine.evidence_verifier import (
    CandidateFindingForVerification,
    EvidenceVerificationStatus,
    verify_candidate_findings,
)


def test_verify_candidate_finding_marks_existing_file_line_and_symbol_verified(tmp_path: Path) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source_file = source_dir / "sample.py"
    source_file.write_text("def handler():\n    return 1\n", encoding="utf-8")

    report = verify_candidate_findings(
        report_id="artifact_report",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Handler is wrong",
                file_path="src/sample.py",
                primary_symbol="handler",
                line_range="1-2",
            )
        ],
        cwd=tmp_path,
    )

    assert report.verified_count == 1
    assert report.failed_count == 0
    assert report.findings[0].status == EvidenceVerificationStatus.VERIFIED


def test_verify_candidate_finding_marks_missing_file_as_failed(tmp_path: Path) -> None:
    report = verify_candidate_findings(
        report_id="artifact_report",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Missing file citation",
                file_path="src/missing.py",
                primary_symbol="ghost",
                line_range="10-12",
            )
        ],
        cwd=tmp_path,
    )

    assert report.failed_count == 1
    assert report.findings[0].status == EvidenceVerificationStatus.FAILED
    assert any(check.check == "file_path" and check.status == EvidenceVerificationStatus.FAILED for check in report.findings[0].checks)


def test_verify_candidate_finding_without_citations_is_unverifiable(tmp_path: Path) -> None:
    report = verify_candidate_findings(
        report_id="artifact_report",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Uncited concern",
            )
        ],
        cwd=tmp_path,
    )

    assert report.unverifiable_count == 1
    assert report.findings[0].status == EvidenceVerificationStatus.UNVERIFIABLE


def test_line_range_check_is_unverifiable_when_no_file_path_cited(tmp_path: Path) -> None:
    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Range without file",
                line_range="1-5",
            )
        ],
        cwd=tmp_path,
    )
    finding = report.findings[0]
    line_range_check = next(c for c in finding.checks if c.check == "line_range")
    assert line_range_check.status == EvidenceVerificationStatus.UNVERIFIABLE
    assert finding.status == EvidenceVerificationStatus.UNVERIFIABLE


def test_symbol_check_is_unverifiable_when_no_file_path_cited(tmp_path: Path) -> None:
    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Symbol without file",
                primary_symbol="handler",
            )
        ],
        cwd=tmp_path,
    )
    finding = report.findings[0]
    symbol_check = next(c for c in finding.checks if c.check == "primary_symbol")
    assert symbol_check.status == EvidenceVerificationStatus.UNVERIFIABLE
    assert finding.status == EvidenceVerificationStatus.UNVERIFIABLE


def test_line_range_with_cited_file_unavailable_is_failed(tmp_path: Path) -> None:
    """Verify that line_range with a cited but unavailable file still FAILED (not UNVERIFIABLE)."""
    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Line range unavailable",
                file_path="src/missing.py",
                line_range="1-5",
            )
        ],
        cwd=tmp_path,
    )
    finding = report.findings[0]
    line_range_check = next(c for c in finding.checks if c.check == "line_range")
    assert line_range_check.status == EvidenceVerificationStatus.FAILED


def test_symbol_with_cited_file_unavailable_is_failed(tmp_path: Path) -> None:
    """Verify that primary_symbol with a cited but unavailable file still FAILED (not UNVERIFIABLE)."""
    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Symbol unavailable",
                file_path="src/missing.py",
                primary_symbol="ghost",
            )
        ],
        cwd=tmp_path,
    )
    finding = report.findings[0]
    symbol_check = next(c for c in finding.checks if c.check == "primary_symbol")
    assert symbol_check.status == EvidenceVerificationStatus.FAILED


def test_path_traversal_is_unverifiable(tmp_path: Path) -> None:
    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Path traversal",
                file_path="../outside.py",
            )
        ],
        cwd=tmp_path,
    )
    finding = report.findings[0]
    file_path_check = next(c for c in finding.checks if c.check == "file_path")
    assert file_path_check.status == EvidenceVerificationStatus.UNVERIFIABLE
    assert finding.status == EvidenceVerificationStatus.UNVERIFIABLE


def test_absolute_path_is_unverifiable(tmp_path: Path) -> None:
    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Absolute path",
                file_path="/etc/passwd",
            )
        ],
        cwd=tmp_path,
    )
    finding = report.findings[0]
    file_path_check = next(c for c in finding.checks if c.check == "file_path")
    assert file_path_check.status == EvidenceVerificationStatus.UNVERIFIABLE
    assert finding.status == EvidenceVerificationStatus.UNVERIFIABLE


def test_binary_file_citation_is_unverifiable(tmp_path: Path) -> None:
    """Write a binary file and verify the finding is UNVERIFIABLE (no exception)."""
    binary_file = tmp_path / "binary.py"
    binary_file.write_bytes(b"\x00\xff\xfe binary content")
    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Binary file",
                file_path="binary.py",
            )
        ],
        cwd=tmp_path,
    )
    finding = report.findings[0]
    # Should be UNVERIFIABLE, not crash with UnicodeDecodeError
    assert finding.status == EvidenceVerificationStatus.UNVERIFIABLE
    # The file_path check should indicate the encoding error
    file_path_checks = [c for c in finding.checks if c.check == "file_path"]
    assert any(c.status == EvidenceVerificationStatus.UNVERIFIABLE for c in file_path_checks)

def test_file_only_citation_of_existing_file_is_verified(tmp_path: Path) -> None:
    """A finding that cites only file_path of an existing in-repo file is VERIFIED."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source_file = source_dir / "sample.py"
    source_file.write_text("def handler():\n    return 1\n", encoding="utf-8")

    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Handler is wrong",
                file_path="src/sample.py",
            )
        ],
        cwd=tmp_path,
    )

    assert report.verified_count == 1
    assert report.failed_count == 0
    assert report.findings[0].status == EvidenceVerificationStatus.VERIFIED
    file_path_check = next(c for c in report.findings[0].checks if c.check == "file_path")
    assert file_path_check.status == EvidenceVerificationStatus.VERIFIED
    assert "Found file at" in file_path_check.detail


def test_escaped_path_with_line_range_and_symbol_is_unverifiable(tmp_path: Path) -> None:
    """An escaped path with line_range and primary_symbol is UNVERIFIABLE, not FAILED."""
    outside_file = tmp_path.parent / "outside.py"
    outside_file.write_text("def my_func():\n    pass\n", encoding="utf-8")

    report = verify_candidate_findings(
        report_id="test",
        candidates=[
            CandidateFindingForVerification(
                stable_id="1234567890abcdef",
                title="Escaped path with symbol",
                file_path="../outside.py",
                line_range="1-1",
                primary_symbol="my_func",
            )
        ],
        cwd=tmp_path,
    )

    assert report.findings[0].status == EvidenceVerificationStatus.UNVERIFIABLE
    file_path_check = next(c for c in report.findings[0].checks if c.check == "file_path")
    assert file_path_check.status == EvidenceVerificationStatus.UNVERIFIABLE
    line_range_check = next(c for c in report.findings[0].checks if c.check == "line_range")
    assert line_range_check.status == EvidenceVerificationStatus.UNVERIFIABLE
    symbol_check = next(c for c in report.findings[0].checks if c.check == "primary_symbol")
    assert symbol_check.status == EvidenceVerificationStatus.UNVERIFIABLE


def test_unread_file_checks_do_not_claim_nothing_was_cited(tmp_path: Path) -> None:
    """An escaped or binary file is never read; the line and symbol checks must say
    that, not report the finding as having cited no line range or symbol."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "blob.bin").write_bytes(b"\x00\xff\xfe binary")
    (tmp_path / "outside.py").write_text("def my_func():\n    pass\n", encoding="utf-8")
    for file_path in ("../outside.py", "blob.bin"):
        report = verify_candidate_findings(
            report_id="report_unread",
            candidates=[
                CandidateFindingForVerification(
                    stable_id="a" * 16, title="t", file_path=file_path, line_range="1-1", primary_symbol="my_func"
                )
            ],
            cwd=repo,
        )
        details = {check.check: check.detail for check in report.findings[0].checks}
        assert report.findings[0].status == EvidenceVerificationStatus.UNVERIFIABLE
        assert "did not cite" not in details["line_range"], file_path
        assert "did not cite" not in details["primary_symbol"], file_path
