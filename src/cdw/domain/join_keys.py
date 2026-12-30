"""Output policy for each equality in a join, separate from the matching criteria."""
from dataclasses import dataclass

from cdw.i18n import tr


def key_options(mode):
    if mode in ("SEMI", "ANTI"):
        return ("left", "omit")
    return ("left", "right", "both", "combine", "omit")


def default_key(mode):
    return {"RIGHT": "right", "FULL": "combine"}.get(mode, "left")


@dataclass(frozen=True)
class JoinKeys:
    left_drop: tuple[str, ...]
    right_drop: tuple[str, ...]
    right_keep: tuple[str, ...]
    combine: tuple[tuple[str, str], ...]

    @classmethod
    def read(cls, step):
        pairs, mode = step["pairs"], step["mode"]
        choices = step.get("key_outputs", [default_key(mode)] * len(pairs))
        if not pairs or len(pairs) != len(choices):
            raise ValueError(tr("plan.invalid"))
        left, right = {}, {}
        combine = {}
        for (a, b), choice in zip(pairs, choices):
            if choice not in key_options(mode):
                raise ValueError(tr("plan.invalid"))
            for mapping, key, keep in ((left, a, choice in ("left", "both", "combine")),
                                       (right, b, choice in ("right", "both"))):
                if mapping.setdefault(key, keep) != keep:
                    raise ValueError(tr("tools.invalid_keys"))
            if choice == "combine" and combine.setdefault(a, b) != b:
                raise ValueError(tr("tools.invalid_keys"))
        return cls(tuple(c for c in left if not left[c]), tuple(c for c in right if not right[c]),
                   tuple(c for c in right if right[c]), tuple(combine.items()))

    def right_columns(self, selected, available):
        if selected:
            keys = {c.casefold() for c in (*self.right_keep, *self.right_drop)}
            return [*self.right_keep, *(c for c in selected if c.casefold() not in keys)]
        return [c for c in available if c not in self.right_drop]
