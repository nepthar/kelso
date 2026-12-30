from dataclasses import dataclass


@dataclass(frozen=True)
class Finding:
  subject: str
  message: str


@dataclass(frozen=True)
class DiagnosticReport:
  problems: tuple[Finding, ...]
  warnings: tuple[Finding, ...]
