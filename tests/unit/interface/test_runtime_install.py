"""D-140: entry points install the adapters behind the application's slots."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from gotham.domain.errors import ConfigError
from gotham.harness.loop import model as loop_model_mod
from gotham.harness.loop.model import LoopModel, configure_loop_model, loop_model
from gotham.interface.composition import install_runtime

SRC = Path(__file__).resolve().parents[3] / "src" / "gotham" / "interface"

#: entry points (pyproject scripts and ``python -m`` mains) and their function
ENTRY_POINTS = [
    ("cli/earnings.py", "main"),
    ("cli/earnings_backfill.py", "main"),
    ("cli/filings_cli.py", "main"),
    ("cli/sec_scraper.py", "main"),
    ("cli/sec_scraper.py", "load_statement_cli"),
    ("workers/earnings_worker.py", "main"),
    ("workers/xbrl_worker.py", "main"),
    ("scripts/backfill_guidance_period_type.py", "main"),
    ("scripts/normalization/backfill_dimension_parents.py", "main"),
    ("scripts/normalization/backfill_parent_linkage.py", "main"),
    ("scripts/normalization/duplicates.py", "main"),
    ("scripts/normalization/prune_disclosure_dimensions.py", "main"),
    ("scripts/normalization/repair_orphan_values.py", "main"),
    ("scripts/normalization/repair_stale_revised_values.py", "main"),
    ("scripts/normalization/repair_net_income_aliases.py", "main"),
    ("scripts/normalization/repair_dimension_rows.py", "main"),
    ("scripts/normalization/check_company.py", "main"),
    ("scripts/normalization/adjust_stock_splits.py", "main"),
    ("scripts/normalization/give_metric_keys.py", "main"),
    ("scripts/normalization/migrate_line_ids.py", "main"),
    ("scripts/normalization/settle_breakdown_links.py", "main"),
    ("scripts/normalization/migrate_theme_metrics.py", "main"),
    ("scripts/store_value_filings.py", "main"),
]


def _calls(path: Path, func: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    (fn,) = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == func]
    return {
        n.func.id
        for n in ast.walk(fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }


@pytest.mark.parametrize(("rel", "func"), ENTRY_POINTS)
def test_every_entry_point_installs_the_runtime(rel, func):
    assert "install_runtime" in _calls(SRC / rel, func)


def test_every_module_with_a_main_guard_is_listed():
    listed = {rel for rel, _ in ENTRY_POINTS}
    guarded = {
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if '__name__ == "__main__"' in p.read_text(encoding="utf-8")
    }
    # run_all only starts the other workers as processes
    assert guarded - {"workers/run_all.py"} <= listed


def test_a_loop_without_an_installed_model_fails_loudly(monkeypatch):
    monkeypatch.setattr(loop_model_mod, "_MODELS", {})
    with pytest.raises(ConfigError, match="install_runtime"):
        loop_model("earnings")


def test_install_runtime_installs_both_loop_models(monkeypatch):
    monkeypatch.setattr(loop_model_mod, "_MODELS", {})
    install_runtime()
    from gotham.infrastructure.config import earnings, filings

    assert loop_model("earnings").settings is earnings
    assert loop_model("filings").settings is filings


def test_filings_require_model_checks_the_configured_name(monkeypatch):
    from gotham.harness.loop.filings_loop import require_configured_model

    seen = []
    monkeypatch.setattr(loop_model_mod, "_MODELS", {})
    configure_loop_model(
        "filings",
        LoopModel(
            settings=object(),  # type: ignore[arg-type]
            build_chat_llm=lambda **_: None,
            require_model=lambda: seen.append(1),
        ),
    )
    require_configured_model()
    assert seen == [1]


@pytest.mark.parametrize(
    "module",
    ["gotham.interface.cli.earnings", "gotham.interface.cli.earnings_backfill"],
)
def test_cli_help_runs_after_the_runtime_is_installed(module, monkeypatch, capsys):
    import importlib

    from gotham.interface import composition

    calls = []
    monkeypatch.setattr(composition, "install_runtime", lambda: calls.append(1))
    with pytest.raises(SystemExit) as exc:
        importlib.import_module(module).main(["--help"])
    assert exc.value.code == 0 and calls == [1]
    assert "usage" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["--ticker", "ACME", "--fiscal-quarter", "2"],
        ["--ticker", "ACME", "--from-year", "2025", "--to-year", "2024"],
    ],
)
def test_backfill_rejects_inconsistent_ranges(argv, monkeypatch, capsys):
    from gotham.interface import composition
    from gotham.interface.cli import earnings_backfill

    monkeypatch.setattr(composition, "install_runtime", lambda: None)
    with pytest.raises(SystemExit) as exc:
        earnings_backfill.main(argv)
    assert exc.value.code == 2
    assert "error:" in capsys.readouterr().out
