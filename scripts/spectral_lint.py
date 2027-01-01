"""Spectral OAS3 linting adapter for the api-specs pipeline."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console

from .utils.constraint_validator import Discrepancy, DiscrepancyType

console = Console()

MISSING_RULES = frozenset(
    {
        "oas3-api-servers",
        "info-contact",
        "operation-tags",
        "oas3-parameter-description",
        "operation-description",
        "info-description",
    }
)

UNUSED_RULES = frozenset(
    {
        "oas3-unused-component",
    }
)

# Spectral severity codes.
ERROR_SEVERITY = 0
WARNING_SEVERITY = 1

# Cap on the violations listed when the gate fails, so a rule that fires on
# every spec cannot bury the log.
MAX_REPORTED_OFFENDERS = 25


def map_violation_to_discrepancy(violation: dict[str, Any]) -> Discrepancy:
    """Convert a Spectral JSON violation to a Discrepancy object."""
    code = violation["code"]
    source = violation.get("source", "")
    filename = Path(source).name if source else ""
    path_parts = violation.get("path", [])
    property_name = ".".join(str(p) for p in path_parts)

    if code in MISSING_RULES:
        discrepancy_type = DiscrepancyType.SPECTRAL_MISSING
    elif code in UNUSED_RULES:
        discrepancy_type = DiscrepancyType.SPECTRAL_UNUSED
    else:
        discrepancy_type = DiscrepancyType.SPECTRAL_INVALID

    return Discrepancy(
        path=filename,
        property_name=property_name,
        constraint_type=f"spectral:{code}",
        discrepancy_type=discrepancy_type,
        spec_value=None,
        api_behavior=None,
        recommendation=violation.get("message", ""),
    )


class SpectralOperationalError(Exception):
    """Raised when there is an operational/infrastructure error in the Spectral pipeline."""


class SpectralAdapter:
    """Run Spectral via direct node runner and convert output to pipeline-compatible format."""

    def __init__(
        self, ruleset: str = ".spectral.mjs", runner_path: str | Path | None = None
    ) -> None:
        """Initialize the Spectral adapter with a ruleset path and optional custom runner path."""
        self.ruleset = Path(ruleset)
        self.runner_path = Path(runner_path) if runner_path else Path("scripts/spectral_runner.mjs")

    def run_lint(self, spec_dir: Path) -> list[dict[str, Any]]:
        """Run Spectral lint on all JSON specs in a directory."""
        files = [path for path in sorted(spec_dir.glob("*.json")) if not path.name.startswith(".")]
        if not files:
            raise SpectralOperationalError(f"No JSON spec files found in {spec_dir}")
        return self.run_files(files)

    def run_files(self, files: list[Path]) -> list[dict[str, Any]]:
        """Run Spectral on the explicit release inventory."""
        node_bin = shutil.which("node")
        if node_bin is None:
            raise SpectralOperationalError("node binary not found")

        if not self.runner_path.exists():
            raise SpectralOperationalError(f"spectral_runner.mjs not found at {self.runner_path}")

        if not self.ruleset.exists():
            raise SpectralOperationalError(f"ruleset file not found at {self.ruleset}")

        file_args = [str(path) for path in files]
        cmd = [
            node_bin,
            str(self.runner_path),
            "--ruleset",
            str(self.ruleset),
            *file_args,
        ]

        console.print(f"[dim]Running Spectral on {len(files)} specs...[/dim]")
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603

        if result.returncode != 0:
            raise SpectralOperationalError(
                f"Spectral runner exited with code {result.returncode}: {result.stderr.strip()}"
            )

        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise SpectralOperationalError("Missing or invalid Spectral findings output") from error
        if not isinstance(report, dict) or report.get("files") != file_args:
            raise SpectralOperationalError(
                "Spectral findings output does not cover the exact inventory"
            )
        violations = report.get("findings")
        if not isinstance(violations, list) or any(
            not isinstance(finding, dict)
            or not isinstance(severity := finding.get("severity"), int)
            or isinstance(severity, bool)
            or severity not in range(4)
            or not isinstance(finding.get("code"), str)
            or not isinstance(finding.get("source"), str)
            or not isinstance(finding.get("message"), str)
            or not isinstance(finding.get("path"), list)
            for finding in violations
        ):
            raise SpectralOperationalError("Malformed Spectral findings output")
        return violations

    def write_report(
        self,
        violations: list[dict[str, Any]],
        output_path: Path,
    ) -> None:
        """Write violations as a pipeline-compatible report."""
        discrepancies = []
        for v in violations:
            d = map_violation_to_discrepancy(v)
            discrepancies.append(
                {
                    "path": d.path,
                    "property_name": d.property_name,
                    "constraint_type": d.constraint_type,
                    "discrepancy_type": d.discrepancy_type.value,
                    "spec_value": d.spec_value,
                    "api_behavior": d.api_behavior,
                    "recommendation": d.recommendation,
                }
            )

        report = {
            "source": "spectral",
            "total_violations": len(violations),
            "discrepancies": discrepancies,
        }

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, indent=2))
        console.print(
            f"[green]Spectral report: {output_path} ({len(discrepancies)} issues)[/green]"
        )

    @staticmethod
    def _report_offenders(
        violations: list[dict[str, Any]],
        severity: int,
    ) -> None:
        """Print the violations that breached the gate.

        The counts alone say nothing actionable: a dangling ``$ref`` reported
        as ``1 errors exceeds max 0`` went undiagnosed through thirteen
        consecutive daily runs because the cause lived only in an uploaded
        artifact. Printing the rule, the file, the location and the message
        makes the log itself sufficient.
        """
        offenders = [v for v in violations if v.get("severity") == severity]
        label = "error" if severity == ERROR_SEVERITY else "warning"
        console.print(f"[red]Offending {label}s ({len(offenders)}):[/red]")

        for violation in offenders[:MAX_REPORTED_OFFENDERS]:
            source = violation.get("source", "")
            filename = Path(source).name if source else "<unknown file>"
            location = ".".join(str(p) for p in violation.get("path", []))
            console.print(
                f"  [red]{violation.get('code', '<unknown rule>')}[/red] "
                f"{filename} {location}: {violation.get('message', '')}"
            )

        remaining = len(offenders) - MAX_REPORTED_OFFENDERS
        if remaining > 0:
            console.print(f"  [dim]... and {remaining} more[/dim]")

    def check_gate(
        self,
        violations: list[dict[str, Any]],
        max_errors: int | None,
        max_warnings: int | None,
    ) -> bool:
        """Check if violations pass the quality gate. Returns True if passed."""
        error_count = sum(1 for v in violations if v.get("severity") == 0)
        warn_count = sum(1 for v in violations if v.get("severity") == 1)

        console.print(f"[dim]Gate check: {error_count} errors, {warn_count} warnings[/dim]")

        if max_errors is not None and error_count > max_errors:
            console.print(f"[red]Gate FAILED: {error_count} errors exceeds max {max_errors}[/red]")
            self._report_offenders(violations, ERROR_SEVERITY)
            return False
        if max_warnings is not None and warn_count > max_warnings:
            console.print(
                f"[red]Gate FAILED: {warn_count} warnings exceeds max {max_warnings}[/red]"
            )
            self._report_offenders(violations, WARNING_SEVERITY)
            return False

        console.print("[green]Gate PASSED[/green]")
        return True


def main() -> int:
    """Main entry point for Spectral linting command."""
    parser = argparse.ArgumentParser(description="Spectral OAS3 linting adapter")
    parser.add_argument(
        "--mode",
        choices=["discover", "gate"],
        default="discover",
        help="discover: pre-reconcile scan; gate: post-reconcile quality check",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/validation.yaml"),
        help="Configuration file path",
    )
    parser.add_argument(
        "--spec-dir",
        type=Path,
        default=None,
        help="Directory containing specs to lint",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output report path",
    )

    args = parser.parse_args()

    config: dict[str, Any] = {}
    if args.config.exists():
        with args.config.open() as f:
            config = yaml.safe_load(f) or {}

    spectral_config = config.get("spectral", {})
    if spectral_config.get("enabled", True) is False:
        console.print("[dim]Spectral linting disabled in config[/dim]")
        return 0

    ruleset = spectral_config.get("ruleset", ".spectral.mjs")
    adapter = SpectralAdapter(ruleset=ruleset)

    try:
        if args.mode == "discover":
            spec_dir = args.spec_dir or Path(
                config.get("transform", {}).get("output_dir", "specs/transformed")
            )
            output = args.output or Path("reports/spectral_report.json")

            violations = adapter.run_lint(spec_dir)
            adapter.write_report(violations, output)

            console.print(f"[bold]Spectral discover: {len(violations)} violations found[/bold]")
            return 0

        # gate mode
        spec_dir = args.spec_dir or Path("release/specs")
        output = args.output or Path("reports/spectral_gate_report.json")
        gate_config = spectral_config.get("gate", {})
        max_errors = gate_config.get("max_errors")
        max_warnings = gate_config.get("max_warnings")

        violations = adapter.run_lint(spec_dir)
        adapter.write_report(violations, output)

        if adapter.check_gate(violations, max_errors, max_warnings) is False:
            return 1
        return 0
    except SpectralOperationalError as e:
        console.print(f"[red]Operational Error: {e}[/red]", style="bold red")
        return 2


if __name__ == "__main__":
    sys.exit(main())
