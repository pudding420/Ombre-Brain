from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _module(path: str) -> ast.Module:
    return ast.parse((ROOT / path).read_text(encoding="utf-8"))


def _functions(path: str) -> dict[str, ast.AsyncFunctionDef | ast.FunctionDef]:
    tree = _module(path)
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
    }


def _args(fn: ast.AsyncFunctionDef | ast.FunctionDef) -> list[str]:
    return [arg.arg for arg in fn.args.args]


def test_feature1_public_sealed_signatures_are_visible() -> None:
    funcs = _functions("src/server.py")
    assert "sealed" in _args(funcs["trace"])
    for name in ("breath_search", "breath_advanced", "dream", "pulse", "letter_read", "I", "boot"):
        assert "include_sealed" in _args(funcs[name])


def test_feature2_seal_ops_include_boot_and_retrieval_tools() -> None:
    tree = _module("src/server.py")
    seal_ops: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "_SEAL_OPS":
                    assert isinstance(node.value, ast.Set)
                    seal_ops = {
                        item.value
                        for item in node.value.elts
                        if isinstance(item, ast.Constant) and isinstance(item.value, str)
                    }
    assert {"boot", "breath", "breath_search", "breath_advanced", "dream", "pulse"} <= seal_ops
    assert "__SEAL_MISSING__" in (ROOT / "src/server.py").read_text(encoding="utf-8")


def test_feature3_trigger_fields_are_exposed() -> None:
    funcs = _functions("src/server.py")
    assert "trigger_date" in _args(funcs["hold"])
    assert "trigger_date" in _args(funcs["trace"])
    assert "trigger_handled" in _args(funcs["trace"])


def test_feature4_conflict_detection_uses_high_similarity_and_skip_merge() -> None:
    hold_core = (ROOT / "src/tools/hold/core.py").read_text(encoding="utf-8")
    common = (ROOT / "src/tools/_common.py").read_text(encoding="utf-8")
    assert "_CONFLICT_SCORE_THRESHOLD = 82.0" in hold_core
    assert "日期不一致" in hold_core
    assert "数字不一致" in hold_core
    assert "skip_merge=bool(conflicts)" in hold_core
    assert "skip_merge: bool = False" in common


def test_feature5_boot_limits_and_mailbox_are_present() -> None:
    funcs = _functions("src/server.py")
    boot_args = _args(funcs["boot"])
    for arg in ("max_tokens", "pinned_chars", "mailbox_message", "feel_min_age_days"):
        assert arg in boot_args
    boot_core = (ROOT / "src/tools/boot/core.py").read_text(encoding="utf-8")
    assert "_PINNED_CHARS = 2000" in boot_core
    assert "_mailbox" in boot_core
    assert "trigger_handled=1" in boot_core


if __name__ == "__main__":
    for name, value in sorted(globals().items()):
        if name.startswith("test_") and callable(value):
            value()
    print("companion_features_static_ok")
