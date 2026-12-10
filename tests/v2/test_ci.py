"""The CI workflow lives where GitHub discovers it, cannot silently pass, and the README refers only to files that exist."""
from __future__ import annotations

import re

import yaml

from .conftest import ROOT

WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def test_workflow_is_discoverable_with_all_triggers_and_never_swallows_failures():
    text = WORKFLOW.read_text()
    wf = yaml.safe_load(text)
    triggers = wf.get("on", wf.get(True))              # YAML 1.1 reads the key "on" as boolean true
    assert {"pull_request", "push", "workflow_dispatch"} <= set(triggers)
    assert "schedule" not in triggers and triggers["push"]["branches"] == ["main"]
    assert "continue-on-error" not in text and "|| true" not in text
    assert set(wf["jobs"]["ci-required"]["needs"]) == {"test", "terraform", "docker"}
    upload = [s for s in wf["jobs"]["eval-gate"]["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload and upload[0]["if"] == "always()"


def test_every_script_and_module_the_workflow_runs_exists():
    text = WORKFLOW.read_text()
    for script in re.findall(r"python (scripts/\S+\.py)", text):
        assert (ROOT / script).is_file(), script
    for module in re.findall(r"python -m (convoiq[\w.]+)", text):
        assert (ROOT / (module.replace(".", "/") + ".py")).is_file(), module


def test_readme_refers_only_to_files_and_make_targets_that_exist():
    readme = (ROOT / "README.md").read_text()
    assert "Makefile.v2" not in readme and "github-actions-ci.yml" not in readme
    targets = set(re.findall(r"^([a-z][a-z-]*):", (ROOT / "Makefile").read_text(), re.M))
    for block in re.findall(r"```bash\n(.*?)```", readme, re.S):
        for line in block.splitlines():
            m = re.match(r"make ([a-z][a-z -]*)", line)
            for t in m.group(1).split() if m else []:
                assert t in targets, t
    for link in re.findall(r"\]\((?!https?:)([^)#]+)\)", readme):
        assert (ROOT / link).exists(), link
