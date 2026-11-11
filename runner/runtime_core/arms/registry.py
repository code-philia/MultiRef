"""Stable identifiers for experiment arms, independent of the generation agent."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Method:
    id: str
    name: str
    kind: str


METHODS = {
    "N": Method("N", "Repository exploration without prefetched references", "control"),
    "G": Method("G", "MulRef reference packet", "proposed"),
}
DEFAULT_ARMS = ("N", "G")
RETRIEVAL_ARMS = ("N", "G")


def validate_arms(arms, *, require_baseline=True):
    """Return ordered, unique known IDs; paired studies must include the control arm N."""
    if not isinstance(arms, (list, tuple)) or not arms:
        raise ValueError("A nonempty list of experiment arms is required")
    if any(not isinstance(arm, str) or arm not in METHODS for arm in arms):
        raise ValueError("Unknown experiment arm; expected one of " + ", ".join(METHODS))
    if len(set(arms)) != len(arms):
        raise ValueError("Experiment arms must be unique")
    if require_baseline and "N" not in arms:
        raise ValueError("Experiment arms must include the control arm N (repository exploration without references)")
    return list(arms)
