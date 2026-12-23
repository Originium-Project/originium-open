"""Current inventory checks never grant publication approval."""
import importlib.util
import json
from pathlib import Path
import shutil

import pytest

ROOT = Path(__file__).parents[1]


def checker():
    spec = importlib.util.spec_from_file_location("current_tree", ROOT / "scripts/check-current.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def current(tmp_path):
    # Copy public files only; never traverse local state or Git metadata.
    spec = importlib.util.spec_from_file_location("guard", ROOT / "scripts/check-release.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    files, errors = guard.inventory(ROOT)
    assert not errors
    for name in files:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    return tmp_path


def test_current_twelve_component_tree_passes():
    assert checker().validate(ROOT, []) == []


@pytest.mark.parametrize("name", ["projects/unlisted/file.txt", "projects/token-flow-demo/extra.js",
                                  "projects/research-mcp/extra.py", "projects/visual-design-skill/extra.md",
                                  "projects/exact-head-merge/extra.sh", "projects/shell-pitfalls/extra.md",
                                  "projects/isolated-browser-launcher/extra.mjs", "projects/agent-push-guards/extra.sh",
                                  "projects/temp-root-runner/extra.mjs", "projects/merge-gate/extra.py",
                                  "projects/failure-tables/extra.md", "projects/graded-exam/extra.mjs",
                                  "projects/seat-tools/extra.sh", "extra.txt"])
def test_current_rejects_unlisted_files(current, name):
    path = current / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("unexpected")
    assert any("unexpected public file" in error for error in checker().validate(current, []))


def test_current_rejects_empty_unlisted_component(current):
    (current / "projects/unlisted").mkdir()
    assert any("component directories" in error for error in checker().validate(current, []))


@pytest.mark.parametrize("name", ["projects/token-flow-demo/app.js",
                                  "projects/visual-design-skill/skills/visual-design/SKILL.md",
                                  "projects/exact-head-merge/merge-exact-head.sh",
                                  "projects/shell-pitfalls/README.md",
                                  "projects/isolated-browser-launcher/browser-launch.mjs",
                                  "projects/agent-push-guards/pre-push",
                                  "projects/temp-root-runner/temp-root.mjs",
                                  "projects/merge-gate/merge-check.py",
                                  "projects/failure-tables/README.md",
                                  "projects/graded-exam/grade.mjs",
                                  "projects/seat-tools/nudge.sh",
                                  "projects/research-mcp/src/originium_research_mcp/server.py"])
def test_current_rejects_modified_payload(current, name):
    with (current / name).open("a") as stream:
        stream.write("\n# changed\n")
    assert any("hash mismatch" in error for error in checker().validate(current, []))


@pytest.mark.parametrize("name", ["release-manifest.json", "projects/token-flow-demo/component-manifest.json",
                                  "projects/visual-design-skill/component-manifest.json",
                                  "projects/exact-head-merge/component-manifest.json",
                                  "projects/shell-pitfalls/component-manifest.json",
                                  "projects/isolated-browser-launcher/component-manifest.json",
                                  "projects/agent-push-guards/component-manifest.json",
                                  "projects/temp-root-runner/component-manifest.json",
                                  "projects/merge-gate/component-manifest.json",
                                  "projects/failure-tables/component-manifest.json",
                                  "projects/graded-exam/component-manifest.json",
                                  "projects/seat-tools/component-manifest.json"])
def test_current_rejects_modified_inventory(current, name):
    path = current / name
    manifest = json.loads(path.read_text())
    manifest["public_paths"].pop()
    path.write_text(json.dumps(manifest))
    assert any("receipt hash mismatch" in error for error in checker().validate(current, []))


@pytest.mark.parametrize("name", ["projects/token-flow-demo/app.js", "projects/visual-design-skill/SOURCES.md",
                                  "projects/exact-head-merge/tests/test-merge-exact-head.sh",
                                  "projects/shell-pitfalls/README.md",
                                  "projects/isolated-browser-launcher/tests/launch.test.mjs",
                                  "projects/agent-push-guards/check-identity.sh",
                                  "projects/temp-root-runner/tests/temp-root.test.mjs",
                                  "projects/merge-gate/test_merge_check_large_pr.py",
                                  "projects/failure-tables/examples/ledger-choice-at-start.md",
                                  "projects/graded-exam/lib/score.mjs",
                                  "projects/seat-tools/test_nudge.py"])
def test_current_rejects_missing_file(current, name):
    (current / name).unlink()
    assert any("missing public file" in error for error in checker().validate(current, []))


@pytest.mark.parametrize("component", ["token-flow-demo", "visual-design-skill", "exact-head-merge", "shell-pitfalls",
                                       "isolated-browser-launcher", "agent-push-guards", "temp-root-runner",
                                       "merge-gate", "failure-tables", "graded-exam", "seat-tools"])
def test_current_rejects_retained_inventory_mismatch(current, component):
    # Re-pin the edited manifest in the catalog so only the retained-file branch can fail.
    import hashlib
    path = current / "projects" / component / "component-manifest.json"
    manifest = json.loads(path.read_text())
    manifest["retained_files"].pop(next(iter(manifest["retained_files"])))
    path.write_text(json.dumps(manifest))
    catalog_path = current / "component-catalog.json"
    catalog = json.loads(catalog_path.read_text())
    catalog["components"][component]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    catalog_path.write_text(json.dumps(catalog))
    assert any("retained hash inventory mismatch" in error for error in checker().validate(current, []))


def test_current_retained_list_covers_all_components():
    module = checker()
    assert set(module.RETAINED) == set(module.COMPONENTS) - {"research-mcp"}


@pytest.mark.parametrize("drift", ["missing", "extra"])
def test_current_rejects_retained_list_drift(monkeypatch, drift):
    module = checker()
    retained = dict(module.RETAINED)
    if drift == "missing":
        retained.pop("visual-design-skill")
    else:
        retained["research-mcp"] = "research"
    monkeypatch.setattr(module, "RETAINED", retained)
    assert module.validate(ROOT, []) == ["retained-file checks must cover every component except research-mcp"]


def test_current_rejects_tracked_private_name_without_read(current):
    assert any("tracked path" in error for error in checker().validate(current, [".env"]))


def test_current_does_not_call_historical_approval_check(monkeypatch):
    module = checker()
    def forbidden(*args):
        raise AssertionError("current checks must not consult or grant publication approval")
    monkeypatch.setattr(module.guard, "approved_tree_errors", forbidden)
    assert module.validate(ROOT, []) == []


def test_historical_guard_still_rejects_expanded_tree():
    module = checker()
    errors = module.guard.validate(ROOT, [], require_approved=True)
    assert any("unexpected public file: projects/token-flow-demo/" in error for error in errors)
    receipt = json.loads((ROOT / "release-manifest.json").read_text())
    assert len(receipt["public_paths"]) == 44


@pytest.mark.parametrize("mutation", ["duplicate", "traversal", "missing-component"])
def test_current_rejects_invalid_catalog(current, mutation):
    path = current / "component-catalog.json"
    catalog = json.loads(path.read_text())
    if mutation == "duplicate":
        catalog["root_paths"].append(catalog["root_paths"][0])
    elif mutation == "traversal":
        catalog["root_paths"].append("../outside")
    else:
        del catalog["components"]["token-flow-demo"]
    path.write_text(json.dumps(catalog))
    assert checker().validate(current, [])
