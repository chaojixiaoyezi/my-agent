"""验证源码模式下宿主与 browser-lite 随包清单的摘要合同。"""

from pathlib import Path

from agent_py_agent.agent.plugin_runtime import (
    _load_canonical_browser_lite_digests,
    _parse_builtin_browser_manifest_doc,
)


def test_browser_lite_canonical_digests_match_bundled_manifest():
    package_root = Path(__file__).resolve().parents[1]
    manifest = package_root / "config" / "builtin_browser_lite_manifest.json"
    expected = _parse_builtin_browser_manifest_doc(manifest.read_bytes())

    assert expected is not None
    assert _load_canonical_browser_lite_digests(package_root=package_root) == expected
