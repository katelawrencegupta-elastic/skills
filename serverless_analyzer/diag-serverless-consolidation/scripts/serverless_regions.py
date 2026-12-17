"""The regions Elastic Cloud Serverless is offered in. One home for that list.

Source of truth: https://www.elastic.co/docs/deploy-manage/deploy/elastic-cloud/regions
(the Serverless regions page). Read on 2026-12-17 and diffed with `check_against_page`. Refresh `SERVERLESS_REGIONS` from the page
when it changes: the page lists "a limited number" of AWS, Azure and GCP regions and says more
will be added.

An ECH deployment in a region that is not listed is not quoted on Serverless. Its workload
stays on ECH, and the quote says so. A region the page lists but a spreadsheet estimator does not
is a different matter: that one is still priced at the provider default and flagged
(see `sizing_fill.match_region`).
"""
from __future__ import annotations

import datetime as dt
import re
import urllib.error
import urllib.request

from constants import REGION_TABLE_STALE_DAYS

SERVERLESS_REGIONS_URL = "https://www.elastic.co/docs/deploy-manage/deploy/elastic-cloud/regions"
SERVERLESS_REGIONS_READ = "2026-12-17"

SERVERLESS_REGIONS: dict[str, frozenset[str]] = {
    "aws": frozenset({
        "ap-northeast-1", "ap-southeast-1", "ap-southeast-2", "ca-central-1", "eu-central-1",
        "eu-west-1", "eu-west-2", "us-east-1", "us-east-2", "us-west-2",
    }),
    "azure": frozenset({
        "australiaeast", "brazilsouth", "canadacentral", "centralus", "eastus", "eastus2",
        "germanywestcentral", "northeurope", "southeastasia", "spaincentral", "swedencentral",
        "uaenorth", "westus2",
    }),
    "gcp": frozenset({
        "asia-northeast1", "asia-south1", "asia-southeast1", "europe-southwest1", "europe-west1",
        "europe-west2", "europe-west3", "europe-west4", "us-central1", "us-east1", "us-east4", "us-west1",
    }),
}


def parse_regions_page(text: str) -> dict[str, set[str]]:
    """The Serverless regions the page lists, by provider, from its markdown tables.

    A `##` heading names the provider (AWS, Azure or GCP) and each `| code | name |` row under it is a region. A
    heading for anything else (Marketplaces) ends the provider, so its examples are not read as regions.
    """
    found: dict[str, set[str]] = {}
    provider = None
    for line in str(text or "").splitlines():
        heading = re.match(r"#{2,}\s+(.*)", line)
        if heading:
            title = heading.group(1).lower()
            provider = "aws" if "amazon" in title or "aws" in title else "azure" if "azure" in title else "gcp" if "google" in title or "gcp" in title else None
            continue
        row = re.match(r"\|\s*([a-z][a-z0-9-]*[0-9a-z])\s*\|", line)
        if provider and row and row.group(1) != "region":
            found.setdefault(provider, set()).add(row.group(1))
    return found


def diff_against_page(text: str) -> dict[str, dict[str, list[str]]]:
    """What the page lists that the table does not (`added`) and what the table has that the page dropped (`removed`)."""
    page = parse_regions_page(text)
    out: dict[str, dict[str, list[str]]] = {}
    for provider in sorted(set(page) | set(SERVERLESS_REGIONS)):
        have, listed = set(SERVERLESS_REGIONS.get(provider, ())), page.get(provider, set())
        if have != listed:
            out[provider] = {"added": sorted(listed - have), "removed": sorted(have - listed)}
    return out


def fetch_regions_page(timeout: float = 10.0) -> str:
    request = urllib.request.Request(SERVERLESS_REGIONS_URL, headers={"Accept": "text/markdown", "User-Agent": "serverless-region-check"})
    with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310 - a fixed https URL
        return resp.read().decode("utf-8", "replace")


def check_against_page(timeout: float = 10.0) -> tuple[str, str]:
    """(status, detail). `match`, `changed` (the table needs refreshing), or `unreachable` (not evidence of a change)."""
    try:
        text = fetch_regions_page(timeout)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return "unreachable", f"the regions page could not be read ({exc})"
    page = parse_regions_page(text)
    if sum(len(v) for v in page.values()) < 10:
        return "unreachable", "the regions page was read but no region tables were found in it, so it was not compared"
    diff = diff_against_page(text)
    if not diff:
        return "match", f"the table matches the live page ({sum(len(v) for v in page.values())} regions)"
    parts = [f"{p}: +{d['added'] or '[]'} -{d['removed'] or '[]'}" for p, d in diff.items()]
    return "changed", "the page differs from SERVERLESS_REGIONS (" + "; ".join(parts) + "). Refresh serverless_regions.py and SERVERLESS_REGIONS_READ"


def region_table_age_days(on=None) -> int | None:
    """Days from the date the table was read to `on` (a date or ISO string; today when None). None if unreadable.

    The quote passes its own run date, so building it again later gives the same answer.
    """
    try:
        read = dt.date.fromisoformat(SERVERLESS_REGIONS_READ)
        when = dt.date.today() if on is None else (on if isinstance(on, dt.date) else dt.date.fromisoformat(str(on)[:10]))
    except ValueError:
        return None
    return (when - read).days


def region_table_is_stale(on=None) -> bool:
    age = region_table_age_days(on)
    return age is not None and age > REGION_TABLE_STALE_DAYS


def _provider(value) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("aws") or text == "amazon":
        return "aws"
    if text.startswith("azure") or text == "microsoft":
        return "azure"
    if text.startswith("gcp") or text.startswith("google"):
        return "gcp"
    return text


def serverless_supports(provider, region) -> bool | None:
    """True when the page lists the region for the provider, False when it does not.

    None when the provider or region is unknown. An unknown region is not evidence that
    Serverless lacks it, so it is never treated as unsupported.
    """
    prov = _provider(provider)
    reg = str(region or "").strip().lower()
    if prov not in SERVERLESS_REGIONS or not reg:
        return None
    return reg in SERVERLESS_REGIONS[prov]


# A US deployment in a region Serverless is not offered in is quoted in the nearest offered region of the
# same provider. The US has no data-residency constraint, and the same provider keeps a marketplace
# purchase valid. Outside the US a region is never swapped: the country may matter, so that workload stays on ECH.
# Each target is a region the page lists. A region already on the page is not in this table.
US_SWAPS: dict[tuple[str, str], str] = {
    ("azure", "southcentralus"): "centralus",
    ("azure", "northcentralus"): "centralus",
    ("azure", "westcentralus"): "centralus",
    ("azure", "westus"): "westus2",
    ("azure", "westus3"): "westus2",
    ("aws", "us-west-1"): "us-west-2",
    ("gcp", "us-west2"): "us-west1",
    ("gcp", "us-west3"): "us-west1",
    ("gcp", "us-west4"): "us-west1",
    ("gcp", "us-south1"): "us-central1",
    ("gcp", "us-east5"): "us-east4",
}


def is_us_region(provider, region) -> bool:
    """True for a United States region of the provider, by how each cloud names them.

    AWS and GCP prefix them `us-`. Azure names end in `us` (`eastus`, `westus3`, `southcentralus`). This only
    decides whether a missing swap is worth saying out loud. It never chooses a region to move a customer to.
    """
    prov = _provider(provider)
    reg = str(region or "").strip().lower()
    if not reg:
        return False
    if prov in ("aws", "gcp"):
        return reg.startswith("us-")
    if prov == "azure":
        return reg.endswith("us") or reg[-1].isdigit() and reg[:-1].endswith("us")
    return False


def us_alternative(provider, region) -> str | None:
    """The offered region a US deployment is quoted in instead, or None. Never a non-US region."""
    return US_SWAPS.get((_provider(provider), str(region or "").strip().lower()))


def deployment_providers(acc: dict) -> dict[str, str]:
    """Each ECH deployment's own cloud provider, from the account's cloud records.

    A multi-cloud account has no single provider. Pricing a Search project in an AWS region against
    the account's Azure provider finds no price or the wrong one, so every project takes the provider
    of the deployments in it.
    """
    out: dict[str, str] = {}
    for row in ((acc.get("cloud") or {}).get("by_deployment") or []):
        if isinstance(row, dict) and row.get("name") and row.get("provider"):
            out[str(row["name"])] = str(row["provider"])
    return out


def group_provider(acc: dict, names, default=None):
    """The provider of the deployments in one project: the most common one, else `default`."""
    known = deployment_providers(acc)
    counts: dict[str, int] = {}
    for name in names or []:
        prov = known.get(str(name))
        if prov:
            counts[prov] = counts.get(prov, 0) + 1
    if not counts:
        return default
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def solution_provider(acc: dict, solution: str, default=None):
    """The provider of the ECH deployments behind one solution, for a project with no regional split."""
    names = [
        d.get("name") for d in (acc.get("solutions") or {}).get("by_deployment") or []
        if isinstance(d, dict) and d.get("platform") != "serverless" and (d.get("solution") or "search") == solution
        and d.get("ingest_source") not in ("inactive", "unsupported_region")
    ]
    return group_provider(acc, names, default)


if __name__ == "__main__":
    import sys
    status, detail = check_against_page()
    print(f"{status}: {detail}")
    sys.exit(0 if status == "match" else 1)
