"""One unique label per Cloud Tracker deployment, derived from `deployment.id`.

Cloud Tracker names are not unique: two deployments can share a name, and one deployment can be renamed. Over 30
days the billing index holds more distinct `deployment.id` values than `deployment.name` values. The report and
every skill that reads it key a deployment by its name, so grouping on the name merges two deployments into one
series, and a rename splits one into two.

The id is the key at the source. Each aggregation groups on `deployment.id`, and the id becomes the name the rest
of the report uses through `Labeler`: the name itself when no other id has it, and `name [id8]` for every id
that shares one. A renamed deployment is one id and takes its latest name. The label is a function of the ids
seen, not of the order they were seen in, so two fetches of one org give one set of labels.
"""
from __future__ import annotations

from collections import Counter

ID_PREFIX = 8


class Labeler:
    """Register every (id, name) from a billing pre-pass, call `finalize`, then ask for labels."""

    def __init__(self) -> None:
        self._name_by_id: dict[str, str] = {}
        self._labels: dict[str, str] = {}
        self._holder: dict[str, str] = {}        # label -> id
        self._base: dict[str, str] = {}          # label -> the name it came from
        self._shared: set[str] = set()           # names more than one id carries
        self._final = False

    def register(self, dep_id: str | None, name: str | None) -> None:
        """Note an id and a name. The last name registered for an id is the one it keeps (its latest)."""
        if dep_id and name:
            self._name_by_id[str(dep_id)] = str(name)

    def finalize(self) -> None:
        count = Counter(self._name_by_id.values())
        self._shared = {name for name, n in count.items() if n > 1}
        for dep_id, name in self._name_by_id.items():
            self._set(dep_id, name, f"{name} [{dep_id[:ID_PREFIX]}]" if name in self._shared else name)
        self._final = True

    def _set(self, dep_id: str, name: str, label: str) -> str:
        self._labels[dep_id] = label
        self._holder[label] = dep_id
        self._base[label] = name
        return label

    def label(self, dep_id: str | None, name: str | None = None) -> str | None:
        """The label for an id, or None when it has no name (nothing to key a deployment by).

        An id the pre-pass did not see (a deployment in telemetry that did not bill) takes its own name, unless
        another id already holds that label or the pre-pass found the name shared: it then gets the suffix.
        """
        if not dep_id:
            return None
        dep_id = str(dep_id)
        if dep_id in self._labels:
            return self._labels[dep_id]
        if not name:
            return None
        name = str(name)
        taken = self._holder.get(name)
        if name in self._shared or (taken is not None and taken != dep_id):
            return self._set(dep_id, name, f"{name} [{dep_id[:ID_PREFIX]}]")
        return self._set(dep_id, name, name)

    def ids(self) -> dict[str, str]:
        """label -> id, one to one."""
        return dict(self._holder)

    def base_name(self, label: str) -> str:
        return self._base.get(label, label)

    def collided(self, label: str) -> bool:
        """True when the label carries a suffix because its name is shared by more than one id."""
        return self._base.get(label, label) != label


def relabel_buckets(agg: dict | None, labeler: Labeler, name_agg: str = "dep_name") -> dict:
    """Turn a terms aggregation on `deployment.id` into the one the report has always read.

    Each bucket's `key` becomes the unique label and the id moves to `deployment_id`. The name comes from the
    bucket's own `dep_name` sub-aggregation. A bucket with no name is dropped, as a terms aggregation on
    `deployment.name` always dropped it. Everything else in the aggregation, `sum_other_doc_count` included, is kept.
    """
    out = dict(agg or {})
    kept = []
    for bucket in out.get("buckets") or []:
        names = ((bucket.get(name_agg) or {}).get("buckets")) or []
        label = labeler.label(bucket.get("key"), names[0].get("key") if names else None)
        if label is None:
            continue
        bucket = dict(bucket)
        bucket["deployment_id"] = bucket["key"]
        bucket["key"] = label
        kept.append(bucket)
    out["buckets"] = kept
    return out
