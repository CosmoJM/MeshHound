"""Dashboard groups (T-310): monitors grouped by their first tag, with a status count per group."""

from __future__ import annotations

from ..i18n import N_, _, word

OTHER = N_("Other")  # the group of monitors without a tag; shown translated
STATUS_ORDER = ("up", "down", "pending", "paused")


def first_tag(tags: str | None) -> str:
    return next((t.strip() for t in (tags or "").split(",") if t.strip()), "")


def summary(counts: dict[str, int]) -> str:
    """'5 up, 1 down': known states first, in a fixed order, then any others."""
    keys = [k for k in STATUS_ORDER if counts.get(k)] + sorted(k for k in counts if k not in STATUS_ORDER)
    return ", ".join(_("%(n)s %(state)s", n=counts[k], state=word(k)) for k in keys)


def group_monitors(monitors: list[dict], grouped: bool = True) -> list[dict]:
    """Groups in name order with "Other" (no tag) last; monitors keep their order inside a group.

    With grouping off, or when no monitor has a tag, it is one unnamed group.
    """
    groups: dict[str, list[dict]] = {}
    for m in monitors:
        groups.setdefault(first_tag(m.get("tags")) if grouped else "", []).append(m)
    if list(groups) == [""]:
        names = [""]
    else:
        groups[OTHER] = groups.pop("", []) + groups.get(OTHER, [])
        names = sorted((n for n in groups if n != OTHER), key=lambda n: (n.casefold(), n)) + (
            [OTHER] if groups[OTHER] else []
        )
    out = []
    for name in names:
        counts: dict[str, int] = {}
        for m in groups[name]:
            counts[m["status"]] = counts.get(m["status"], 0) + 1
        label = _(OTHER) if name == OTHER else name
        out.append(
            {"name": name, "label": label, "monitors": groups[name], "counts": counts, "summary": summary(counts)}
        )
    return out
