"""Doc lint for the consolidation skill.

Retired phrases stay in the docs until the Phase 4 rewrite, so that check fails
on purpose. Check names and brief keys are required now.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
DOCS = [
    SKILL / "SKILL.md",
    SKILL / "references" / "calculations.md",
    SKILL / "references" / "sizing-cells.md",
]
RETIRED = (
    "measured month",
    "at the measured month",
    "month 36",
    "month-36",
    "1 month",
    "cb254",
    "0.60",
    "serverless-consolidation-plan",
    "serverless_analyzer/diag_artifacts",
)


def _check_names() -> set[str]:
    tree = ast.parse((HERE / "quote_checks.py").read_text())
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # _share_limit_row takes the check name as its first argument, so a check built that
        # way is just as real as one with the literal inline.
        if not isinstance(func, ast.Name) or func.id not in {"_integrity_row", "_share_limit_row"}:
            continue
        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            names.add(node.args[0].value)
    return names


def _warning_checks() -> set[str]:
    """Every check name the code can mark `warning`, read from quote_checks.py.

    A function that assigns a `warning` key owns every check name it builds. A check that takes its name as
    an argument (`_share_limit_row`) is a warning where a call site passes `blocks_quote=False`.
    """
    tree = ast.parse((HERE / "quote_checks.py").read_text())

    def literal_name(call: ast.Call) -> str | None:
        func = call.func
        if isinstance(func, ast.Name) and func.id in {"_integrity_row", "_share_limit_row"} and call.args:
            arg = call.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                return arg.value
        return None

    names: set[str] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        sets_warning = any(
            isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and t.slice.value == "warning" for t in node.targets
            )
            for node in ast.walk(fn)
        )
        if fn.name != "_share_limit_row" and sets_warning:
            names |= {n for n in (literal_name(c) for c in ast.walk(fn) if isinstance(c, ast.Call)) if n}
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and literal_name(call) and any(
            kw.arg == "blocks_quote" and isinstance(kw.value, ast.Constant) and kw.value.value is False for kw in call.keywords
        ):
            names.add(literal_name(call))
    return names


# Identifies the run. Nothing is read from these to write a quote, so SKILL.md does not list them.
BRIEF_IDENTITY_KEYS = {"customer", "date", "run_key", "organization_id", "organization_ids"}


def _emitted_brief_keys() -> set[str]:
    """The top-level keys `consolidation_brief` writes, read from run_consolidation.py."""
    tree = ast.parse((HERE / "run_consolidation.py").read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "consolidation_brief")
    keys: set[str] = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "out" and isinstance(node.value, ast.Dict):
                keys |= {k.value for k in node.value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id == "out" \
                    and isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                keys.add(target.slice.value)
    return keys


def _table_checks() -> set[str]:
    text = (SKILL / "references" / "calculations.md").read_text()
    found = set()
    in_table = False
    for line in text.splitlines():
        if line.startswith("| Check |"):
            in_table = True
            continue
        if in_table and line.startswith("|---"):
            continue
        if in_table and line.startswith("|"):
            cell = line.split("|")[1].strip()
            if cell:
                found.add(cell)
            continue
        if in_table and not line.startswith("|"):
            break
    return found


def _brief_keys() -> set[str]:
    text = (SKILL / "SKILL.md").read_text()
    keys = set()
    for line in text.splitlines():
        if "per_cluster_plan" in line:
            keys.add("per_cluster_plan")
        if line.strip().startswith("Quote only when") or "from the brief:" in line:
            chunk = line
            while "`" in chunk:
                left, _, rest = chunk.partition("`")
                key, _, chunk = rest.partition("`")
                if key and key.isidentifier():
                    keys.add(key)
    return keys


class ModuleBoundaryTests(unittest.TestCase):
    """What a module publishes is a decision, not a side effect of a star import."""

    SCRIPTS = sorted(
        path for path in HERE.glob("*.py")
        if not path.name.startswith("test_")
    )

    def test_no_module_star_imports_a_sibling(self):
        offenders = [
            f"{path.name}:{index + 1}"
            for path in self.SCRIPTS
            for index, line in enumerate(path.read_text().splitlines())
            if line.startswith("from ") and line.rstrip().split("#")[0].rstrip().endswith("import *")
        ]
        self.assertEqual(
            offenders, [],
            "a star import re-exports every name it received, so which copy of a duplicated "
            "constant wins depends on import order. Import the names you use.",
        )

    def test_no_module_computes_all_from_globals(self):
        offenders = [
            path.name for path in self.SCRIPTS
            if "__all__ = [name for name in globals()" in path.read_text()
        ]
        self.assertEqual(offenders, [], "__all__ built from globals() re-exports imports and privates")

    def test_no_module_re_exports_another_module(self):
        import importlib
        import sys
        import types
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        leaked = {}
        for path in self.SCRIPTS:
            try:
                module = importlib.import_module(path.stem)
            except Exception:  # an entry point that needs credentials to import
                continue
            names = getattr(module, "__all__", None)
            if names is None:
                continue
            found = sorted(n for n in names if isinstance(getattr(module, n, None), types.ModuleType))
            if found:
                leaked[path.name] = found
        self.assertEqual(leaked, {}, "__all__ should not publish imported modules")

    def test_a_constant_has_one_home(self):
        import ast
        import collections
        seen = collections.defaultdict(list)
        for path in self.SCRIPTS:
            for node in ast.parse(path.read_text()).body:
                targets = []
                if isinstance(node, ast.Assign):
                    targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    targets = [node.target.id]
                for name in targets:
                    if name.lstrip("_").isupper() and len(name.lstrip("_")) > 2:
                        seen[name].append(path.name)
        # Per-module anchors, not shared values: HERE is each module's own directory, and
        # ORG_SKILL resolves the same path once per import family (the families never merge).
        # Path anchors each entry point resolves for itself. They are the same value, computed
        # from the module's own location, and the trees that define them never merge.
        local = {"HERE", "ORG_SKILL", "K360_SCRIPTS", "K360"}
        duplicated = {
            name: files for name, files in seen.items()
            if len(files) > 1 and name not in local
        }
        self.assertEqual(
            duplicated, {},
            "a constant defined in two modules drifts silently; give it one home",
        )


class DocLintTests(unittest.TestCase):
    def test_retired_phrases_are_gone(self):
        hits = []
        for path in DOCS:
            raw = path.read_text()
            if "_Serverless_" in raw:
                hits.append(f"{path.name}: _Serverless_")
            text = raw.lower()
            for phrase in RETIRED:
                if phrase.lower() in text:
                    hits.append(f"{path.name}: {phrase}")
        self.assertEqual(hits, [])

    def test_every_weighted_check_is_real_and_documented(self):
        """A weight on a name no check emits would silently never count."""
        import sys
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        from constants import CONFIDENCE_WEIGHTS
        emitted = _check_names()
        self.assertEqual(sorted(set(CONFIDENCE_WEIGHTS) - emitted), [])
        self.assertEqual(sorted(set(CONFIDENCE_WEIGHTS) - _table_checks()), [])
        text = (SKILL / "references" / "calculations.md").read_text()
        for name in CONFIDENCE_WEIGHTS:
            self.assertIn(name, text)

    def test_every_integrity_check_is_in_the_table(self):
        missing = _check_names() - _table_checks()
        self.assertEqual(missing, set())

    def test_every_brief_key_in_the_skill_is_emitted(self):
        source = (HERE / "run_consolidation.py").read_text()
        missing = [key for key in sorted(_brief_keys()) if f'"{key}"' not in source and f"'{key}'" not in source]
        self.assertEqual(missing, [])


    def test_every_check_that_can_warn_is_named_in_the_warning_lists(self):
        """SKILL.md and calculations.md each list the checks that warn instead of failing the quote."""
        skill = next(line for line in (SKILL / "SKILL.md").read_text().splitlines() if " are warnings" in line)
        calc = next(line for line in (SKILL / "references" / "calculations.md").read_text().splitlines() if " are the exception" in line)
        warns = _warning_checks()
        self.assertTrue(warns, "no warning check found: the AST scan is broken")
        self.assertEqual(sorted(n for n in warns if n not in skill), [], "missing from SKILL.md")
        self.assertEqual(sorted(n for n in warns if n not in calc), [], "missing from calculations.md")

    def test_the_brief_keys_the_run_writes_are_named_in_the_skill(self):
        """The other direction of the brief-key test: a key the brief carries and the skill never mentions."""
        keys = _emitted_brief_keys()
        self.assertGreater(len(keys), 20, "the AST scan of consolidation_brief is broken")
        unlisted = keys - _brief_keys() - BRIEF_IDENTITY_KEYS
        self.assertEqual(sorted(unlisted), [])

    def test_no_document_describes_the_retired_25_percent_steps(self):
        """The plan is the ceiling and the floor. A step the code cannot produce must not be in the docs."""
        hits = []
        for path in DOCS + [SKILL.parent / "README.md"]:
            text = path.read_text()
            for phrase in ("round(previous", "−25%", "25% fewer", "at every step down to the floor", "## 2–5 projects"):
                if phrase in text:
                    hits.append(f"{path.name}: {phrase}")
        self.assertEqual(hits, [])


class PageOrderTests(unittest.TestCase):
    """canvas-layout.md section 11 lists the pages the renderer emits, in the order it emits them."""

    LAYOUT = SKILL.parent / "k360-account-analysis" / "references" / "canvas-layout.md"
    # Sections that exist only for some accounts and that no offline fixture exercises.
    NOT_IN_FIXTURES = {"Search inference, priced as EIS"}

    @staticmethod
    def _rendered(kind: str) -> dict[str, list[str]]:
        import re
        import sys
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import _test_support  # noqa: F401  (puts the renderer on the path)
        from consolidation import build_consolidation
        from fixture_loader import CASES, load_case
        from render_pdf import render_appendix_html, render_consolidation_html
        render = render_consolidation_html if kind == "consolidation" else render_appendix_html
        out = {}
        for name in CASES:
            account, infra = load_case(name)
            account["consolidation"] = build_consolidation(account, infra)
            out[name] = [re.sub("<[^>]+>", "", t) for t in re.findall(r"<section class='sec[^']*'><h2>(.*?)</h2>", render(account))]
        return out

    def _documented(self, heading: str) -> list[str]:
        """Bold titles on the numbered lines under a `### <heading>` line of section 11."""
        import re
        lines = self.LAYOUT.read_text().splitlines()
        start = next(i for i, line in enumerate(lines) if line.strip() == f"### {heading}")
        titles = []
        for line in lines[start + 1:]:
            if line.startswith("#"):
                break
            m = re.match(r"\d+\. \*\*(.+?)\*\*", line)
            if m:
                titles.append(m.group(1))
        return titles

    @staticmethod
    def _is_subsequence(part: list[str], whole: list[str]) -> bool:
        it = iter(whole)
        return all(any(t == w for w in it) for t in part)

    def test_the_consolidation_pdf_pages_are_documented_in_order(self):
        documented = self._documented("Consolidation PDF")
        self.assertTrue(documented, "section 11 has no numbered page list under '### Consolidation PDF'")
        rendered = self._rendered("consolidation")
        for case, titles in rendered.items():
            self.assertEqual([t for t in titles if t not in documented], [], f"{case}: rendered but not documented")
            self.assertTrue(self._is_subsequence(titles, documented), f"{case}: documented in a different order than rendered: {titles}")
        seen = {t for titles in rendered.values() for t in titles}
        self.assertEqual(sorted(set(documented) - seen - self.NOT_IN_FIXTURES), [], "documented but never rendered")

    def test_the_appendix_pages_are_documented_in_order(self):
        documented = self._documented("Appendix document")
        for case, titles in self._rendered("appendix").items():
            self.assertEqual(titles, [t for t in documented if t in titles], case)
            self.assertEqual([t for t in titles if t not in documented], [], case)

    def test_no_document_numbers_a_page_of_the_consolidation_pdf(self):
        """The cover starts the second page and can run over, so a page number is wrong somewhere. Name the page."""
        import re
        hits = []
        for path in DOCS + [SKILL.parent / "README.md"]:
            for n, line in enumerate(path.read_text().splitlines(), 1):
                if re.search(r"\b[Pp]ages? [0-9]\b", line):
                    hits.append(f"{path.name}:{n}")
        self.assertEqual(hits, [])


class FailurePolicyTableTests(unittest.TestCase):
    """SKILL.md says, step by step, which failures stop a run, which leave a draft and which continue."""

    @staticmethod
    def _section() -> str:
        text = (SKILL / "SKILL.md").read_text()
        start = text.index("## When a step fails")
        end = text.find("\n## ", start + 5)
        return text[start:end if end != -1 else None]

    def test_the_table_exists_and_names_every_outcome(self):
        section = self._section()
        for outcome in ("Stops the run", "Draft", "Continues"):
            self.assertIn(outcome, section)

    def test_every_limit_code_the_table_names_is_one_the_run_records(self):
        import re
        source = (HERE / "run_consolidation.py").read_text()
        codes = sorted(set(re.findall(r"`([a-z][a-z]*(?:_[a-z]+)+)`", self._section())))
        self.assertTrue(codes, "the table names no limit code")
        self.assertEqual([c for c in codes if f'"{c}"' not in source], [])

    def test_a_failed_integrity_check_is_a_draft_in_the_skill(self):
        text = (SKILL / "SKILL.md").read_text()
        self.assertIn("draft_reasons", text)
        self.assertIn("integrity failed", text)


class RunSectionTests(unittest.TestCase):
    """The Run section says what has to be true before the first run, and what a run writes."""

    @staticmethod
    def _between(start: str, end: str) -> str:
        text = (SKILL / "SKILL.md").read_text()
        a = text.index(start)
        b = text.index(end, a + len(start))
        return text[a:b]

    def test_the_first_run_prerequisites_are_stated(self):
        section = self._between("## Before the first run", "## What a run writes")
        for needle in ("--preflight", "--allow-dirty", "exit 2", "VPN", "daily", "--diags-dir"):
            self.assertIn(needle, section)

    def test_what_a_run_writes_to_drive_is_stated(self):
        section = self._between("## What a run writes", "## Read the brief")
        for needle in ("Drive", "--skip-pdf-upload", "trash", "--fresh", "plan_sheets"):
            self.assertIn(needle, section)

    def test_the_first_command_in_the_run_section_is_the_preflight(self):
        text = (SKILL / "SKILL.md").read_text()
        run = text[text.index("## Run"):text.index("## Before the first run")]
        first = run[run.index("run_consolidation.py"):].split("\n\n", 1)[0]
        self.assertIn("--preflight", first)


class NoRetentionDefaultTests(unittest.TestCase):
    """A retention month is measured or absent. No default age or month stands in for it."""

    RETIRED_DEFAULT = (
        "fallback_30d", "retention_month_fallback", "retention_30d_assumed", "retention_blended_share",
        "retention_assumed_share", "RETENTION_FALLBACK_DAYS", "RETENTION_ASSUMED_MAX_SHARE",
        "30-day default", "30-day assumed", "30-day assumption",
    )

    def test_docs_do_not_describe_a_retention_default(self):
        for doc in DOCS:
            text = doc.read_text()
            for phrase in self.RETIRED_DEFAULT:
                self.assertNotIn(phrase, text, f"{doc.name} still mentions {phrase!r}")

    def test_code_has_no_retention_default_constant_or_age(self):
        import constants
        self.assertFalse(hasattr(constants, "RETENTION_FALLBACK_DAYS"))
        self.assertFalse(hasattr(constants, "RETENTION_ASSUMED_MAX_SHARE"))
        source = (HERE / "admin_diags.py").read_text()
        self.assertNotIn("default_age", source)
        self.assertNotIn("fallback_30d", (HERE / "diag_inputs.py").read_text())

    @staticmethod
    def _sources():
        return [path for path in sorted(HERE.glob("*.py")) if not path.name.startswith("test_") and path.name != "_test_support.py"]

    def test_no_source_defaults_the_written_month_with_or(self):
        """`estimate_months or 12` writes a month the bundles never measured the moment the value is falsy."""
        import re
        hits = []
        for path in self._sources():
            for n, line in enumerate(path.read_text().splitlines(), 1):
                if re.search(r"\bor\s+(ESTIMATE_MONTHS|12)\b", line) and "estimate_months" in line:
                    hits.append(f"{path.name}:{n}")
        self.assertEqual(hits, [])

    def test_no_source_string_or_docstring_describes_a_30_day_default(self):
        phrases = ("else 30 days", "Assumed 30-day", "assumed 30-day", "30-day default", "defaults to 30 days")
        hits = []
        for path in self._sources():
            text = path.read_text()
            for phrase in phrases:
                if phrase in text:
                    hits.append(f"{path.name}: {phrase}")
        self.assertEqual(hits, [])

    def test_the_documented_limit_codes_are_the_emitted_ones(self):
        calc = (SKILL / "references" / "calculations.md").read_text()
        emitted = (HERE / "diag_account.py").read_text()
        for code in ("retention_month_missing", "retention_unaged"):
            self.assertIn(code, calc)
            self.assertIn(f'"{code}"', emitted)


class SearchWorkloadWordingTests(unittest.TestCase):
    """Search QPS, complexity and hour shares come from the proxy logs, and docs/s from the bundles."""

    FILES = ("es3_estimate.py", "search_sheet.py", "search_inputs.py", "diag_account.py", "consolidation.py",
             "consolidation_scope.py")
    RETIRED = ("day averages from index telemetry", "Cloud Tracker index telemetry", "from Cloud Tracker telemetry",
               "exact-window Cloud Tracker")

    def test_no_user_visible_text_names_cloud_tracker_as_the_search_workload_source(self):
        for name in self.FILES:
            text = (HERE / name).read_text()
            for phrase in self.RETIRED:
                self.assertNotIn(phrase, text, f"{name} still says {phrase!r}")

    def test_the_basis_note_says_what_was_measured(self):
        import es3_estimate
        proxy = es3_estimate.workload_basis_note({"source": es3_estimate.PROXY_SOURCE})
        self.assertIn("95th percentile", proxy)
        self.assertIn("median hourly p90", proxy)
        self.assertIn("not a day average", proxy)
        other = es3_estimate.workload_basis_note({"source": "k360"})
        self.assertNotIn("proxy", other)
        self.assertNotIn("proxy", es3_estimate.workload_basis_note(None))


class LimitCodesAreDocumentedTests(unittest.TestCase):
    """Every limit the scripts record is named in calculations.md, so a reader of a brief can look it up."""

    PATTERNS = (
        r'"code":\s*"([a-z_0-9]+)"',
        r'(?:note_limit|warn|stage)\(\s*[A-Za-z_\.]*,?\s*"([a-z_0-9]+)"',
        r'\bstage\(\s*"([a-z_0-9]+)"',
    )

    def _emitted(self) -> dict[str, set[str]]:
        import re
        found: dict[str, set[str]] = {}
        for path in sorted(HERE.glob("*.py")):
            if path.name.startswith("test_") or path.name == "_test_support.py":
                continue
            text = path.read_text()
            for pattern in self.PATTERNS:
                for match in re.finditer(pattern, text):
                    found.setdefault(match.group(1), set()).add(path.name)
        return found

    def test_every_emitted_limit_code_is_in_the_reference(self):
        doc = (SKILL / "references" / "calculations.md").read_text()
        emitted = self._emitted()
        self.assertGreater(len(emitted), 20)                      # the scan found the codes, not nothing
        missing = {code: sorted(files) for code, files in emitted.items() if f"`{code}`" not in doc}
        self.assertEqual(missing, {}, "limit codes recorded by the scripts and not named in calculations.md")


class SecurityGateFigureIsDocumentedTests(unittest.TestCase):
    """`cps_addon_monthly` is the gate figure, not the cell E73. The docs have to say so where a reader looks."""

    def test_every_doc_that_describes_the_gate_names_the_fold_and_the_kept_cell(self):
        for doc in DOCS:
            text = doc.read_text()
            self.assertIn("cps_addon_monthly", text, doc.name)
            self.assertIn("cps_addon_e73", text, f"{doc.name} does not say where the sheet's own E73 is kept")

    def test_the_fold_the_docs_describe_is_what_the_code_does(self):
        from quote_checks import money, security_readback
        base = {"monthly_steady_state": 1650.0, "cps_addon_monthly": 0, "ingest_monthly": 700.0,
                "retention_monthly": 300.0, "support_monthly": 150.0}
        folded = security_readback(base, 12)
        self.assertEqual(money(folded["cps_addon_monthly"]), 500.0)         # E73 (0) plus other_addons_monthly (500)
        self.assertEqual(folded["cps_addon_e73"], 0)                         # the cell itself
        self.assertTrue(folded["addon_note"])
        unchecked = security_readback({**base, "support_monthly": None}, 12)
        self.assertIsNone(unchecked["cps_addon_monthly"])                    # null when the lines cannot be checked
        self.assertEqual(unchecked["cps_addon_e73"], 0)
        untouched = security_readback({**base, "monthly_steady_state": 1150.0}, 12)
        self.assertEqual(untouched["cps_addon_monthly"], 0)                  # nothing folded: it is the cell
        self.assertNotIn("cps_addon_e73", untouched)
if __name__ == "__main__":
    unittest.main()
