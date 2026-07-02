"""Gate result/report dataclasses + markdown emitter."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class GateResult:
    name: str
    passed: bool
    detail: str
    metric: dict[str, Any] = field(default_factory=dict)
    remediation: str | None = None


@dataclass
class GateReport:
    results: list[GateResult]
    timestamp: datetime
    strategy_id: str

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.results if not r.passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "timestamp": self.timestamp.isoformat(),
            "passed": self.passed,
            "failed_count": self.failed_count,
            "results": [
                {
                    "name": r.name,
                    "passed": r.passed,
                    "detail": r.detail,
                    "metric": r.metric,
                    "remediation": r.remediation,
                }
                for r in self.results
            ],
        }

    def to_markdown(self) -> str:
        verdict = "PASS" if self.passed else f"FAIL ({self.failed_count}/{len(self.results)} gates failed)"
        lines = [
            f"# Gate Report — strategy-{self.strategy_id} — {self.timestamp.isoformat()}",
            "",
            f"## Result: {verdict}",
            "",
            "| Gate | Status | Detail |",
            "|---|---|---|",
        ]
        for r in self.results:
            status = "PASS" if r.passed else "FAIL"
            lines.append(f"| {r.name} | {status} | {r.detail} |")
        failures = [r for r in self.results if not r.passed and r.remediation]
        if failures:
            lines.append("")
            lines.append("## Recommended remediations")
            for i, r in enumerate(failures, 1):
                lines.append(f"{i}. **{r.name}**: {r.remediation}")
        return "\n".join(lines) + "\n"
