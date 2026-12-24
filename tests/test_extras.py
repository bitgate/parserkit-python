from __future__ import annotations

import subprocess
import sys

import pytest


def run_python(code: str) -> str:
    """Runs code in a Python of its own, with nothing imported yet."""
    return subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True).stdout


def test_imports_no_framework() -> None:
    assert run_python("import sys, parserkit; print({'langchain_core', 'llama_index'} & {*sys.modules})") == "set()\n"


@pytest.mark.parametrize(
    ("module", "framework", "extra"),
    [
        ("parserkit.langchain", "langchain_core", "parserkit[langchain]"),
        ("parserkit.llama_index", "llama_index", "parserkit[llama-index]"),
    ],
)
def test_says_which_extra_is_missing(module: str, framework: str, extra: str) -> None:
    code = f"""
import sys

sys.modules["{framework}"] = None
try:
    import {module}
except ImportError as error:
    print(error)
"""
    assert f'pip install "{extra}"' in run_python(code)
