from pathlib import Path

from company_check import graph

DOCUMENT = Path(__file__).parent.parent / "docs" / "graph.md"


def test_the_diagram_in_the_docs_is_the_graph():
    assert DOCUMENT.read_text() == graph.mermaid_document(), "run: company-check graph > docs/graph.md"


def test_the_diagram_shows_the_branches_and_the_repair():
    document = graph.mermaid_document()

    for edge in ("company -.-> courts", "company -.-> __end__", "verify -.-> summarize", "compose --> __end__"):
        assert edge in document
