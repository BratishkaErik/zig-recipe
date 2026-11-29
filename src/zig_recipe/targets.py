"""Parse Zig target triples and simplify target sets into (cpu, os, abi) rules."""

from __future__ import annotations

from dataclasses import dataclass

from zig_recipe.errors import ConfigError
from zig_recipe.i18n import _


@dataclass(frozen=True, slots=True)
class TargetTriple:
    """A parsed Zig target like `x86_64-linux-gnu` or `aarch64-macos`."""

    raw: str
    cpu: str
    os: str
    abi: str | None = None

    @classmethod
    def parse(cls, raw: str) -> TargetTriple:
        """Parse `<cpu>-<os>` or `<cpu>-<os>-<abi>`, dropping version suffixes."""
        cleaned = raw.strip()
        if not cleaned:
            raise ConfigError(_("Target triple cannot be empty."))
        parts = cleaned.split("-")
        if len(parts) not in (2, 3) or any(not p for p in parts):
            raise ConfigError(
                _(
                    "Invalid Zig target triple {raw!r}: "
                    "expected '<cpu>-<os>' or '<cpu>-<os>-<abi>'."
                ).format(raw=raw)
            )
        cpu = parts[0]
        os_name = parts[1].split(".", 1)[0]
        abi = parts[2].split(".", 1)[0] if len(parts) == 3 else None
        if not os_name or (abi is not None and not abi):
            raise ConfigError(_("Invalid Zig target triple {raw!r}.").format(raw=raw))
        return cls(raw=cleaned, cpu=cpu, os=os_name, abi=abi)


@dataclass(frozen=True, slots=True)
class TargetCondition:
    """Matches targets by CPU, OS, and/or ABI (None means wildcard)."""

    cpu: str | None = None
    os: str | None = None
    abi: str | None = None

    def matches(self, triple: TargetTriple) -> bool:
        return (
            (self.cpu is None or triple.cpu == self.cpu)
            and (self.os is None or triple.os == self.os)
            and (self.abi is None or triple.abi == self.abi)
        )

    @property
    def specificity(self) -> int:
        return (
            (1 if self.cpu is not None else 0)
            + (1 if self.os is not None else 0)
            + (1 if self.abi is not None else 0)
        )

    @property
    def priority_key(self) -> tuple[int, int, str, str, str]:
        """Sort key: fewer axes first, then os > abi > cpu."""
        axis_rank = (
            (0 if self.os is not None else 1) * 4
            + (0 if self.abi is not None else 1) * 2
            + (0 if self.cpu is not None else 1)
        )
        return (self.specificity, axis_rank, self.os or "", self.abi or "", self.cpu or "")

    def to_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.cpu is not None:
            out["cpu"] = self.cpu
        if self.os is not None:
            out["os"] = self.os
        if self.abi is not None:
            out["abi"] = self.abi
        return out

    def format_short(self) -> str:
        parts = [f"{k}={v}" for k, v in self.to_dict().items()]
        return ", ".join(parts)


@dataclass(frozen=True, slots=True)
class TargetFeatureCondition:
    """A combined target + feature rule like `cpu=aarch64 && gpu`."""

    target: TargetCondition
    features: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"target": self.target.to_dict(), "features": list(self.features)}

    def format_short(self) -> str:
        return f"{self.target.format_short()} && {' && '.join(self.features)}"


def simplify_target_conditions(
    all_targets: tuple[TargetTriple, ...],
    matched_raw: frozenset[str],
) -> tuple[TargetCondition, ...] | None:
    """Reduce a set of matched targets to the shortest exact `(cpu, os, abi)` rules.

    Returns `None` if every target matched (no condition needed), `()` if none
    matched, or a small tuple of rules that cover `matched_raw` without matching
    any other target in `all_targets`.
    """
    if not matched_raw:
        return ()
    all_raw = {t.raw for t in all_targets}
    if matched_raw >= all_raw:
        return None

    # Keep only rules that never accidentally match an unselected target.
    candidates: dict[TargetCondition, frozenset[str]] = {}
    matched_triples = tuple(t for t in all_targets if t.raw in matched_raw)

    raw_candidates: set[TargetCondition] = set()
    for t in matched_triples:
        raw_candidates.add(TargetCondition(os=t.os))
        raw_candidates.add(TargetCondition(cpu=t.cpu))
        if t.abi is not None:
            raw_candidates.add(TargetCondition(abi=t.abi))
            raw_candidates.add(TargetCondition(os=t.os, abi=t.abi))
            raw_candidates.add(TargetCondition(cpu=t.cpu, abi=t.abi))
            raw_candidates.add(TargetCondition(cpu=t.cpu, os=t.os, abi=t.abi))
        raw_candidates.add(TargetCondition(cpu=t.cpu, os=t.os))

    for cond in raw_candidates:
        covered = frozenset(t.raw for t in all_targets if cond.matches(t))
        if covered and covered <= matched_raw:
            candidates[cond] = covered

    # Greedily pick rules covering the most remaining targets, breaking ties by simplicity.
    uncovered = set(matched_raw)
    selected: list[TargetCondition] = []
    while uncovered:
        best_cond = min(
            (c for c, cov in candidates.items() if cov & uncovered),
            key=lambda c: (-len(candidates[c] & uncovered), c.priority_key),
        )
        selected.append(best_cond)
        uncovered -= candidates[best_cond]

    return tuple(sorted(selected, key=lambda c: c.priority_key))
