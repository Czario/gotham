"""Balance sheet parenthetical lines join the balance sheet (D-190)."""

from types import SimpleNamespace

from gotham.infrastructure.xbrl.parser import _concept_names, _merge_companion_root


def node(name, *children):
    return SimpleNamespace(concept_name=name, children=list(children))


def test_parenthetical_lines_go_under_the_shared_root():
    main = [node("Root", node("Assets"), node("CommonStockValue"))]
    companion = node("Root", node("CommonStockSharesAuthorized"), node("Assets"))
    _merge_companion_root(main, companion, _concept_names(main))
    assert [c.concept_name for c in main[0].children] == [
        "Assets",
        "CommonStockValue",
        "CommonStockSharesAuthorized",
    ]


def test_a_root_the_statement_does_not_have_is_added_whole():
    main = [node("Root", node("Assets"))]
    _merge_companion_root(main, node("Other", node("X")), _concept_names(main))
    assert [m.concept_name for m in main] == ["Root", "Other"]
