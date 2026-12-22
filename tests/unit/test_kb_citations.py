"""Tests for citation context building and validation."""

from services.kb.citations import build_context, parse_and_validate


def _hits():
    return [
        {
            "chunk_id": "c1",
            "doc_id": "A02",
            "title": "贵州茅台2025年年报",
            "pages": [6],
            "page_source": "locator",
            "citable_page": True,
            "content": "营业收入 168,838,102,514.79 元",
        },
        {
            "chunk_id": "c2",
            "doc_id": "B01",
            "title": "研报",
            "pages": [],
            "page_source": None,
            "citable_page": False,
            "content": "summary 内容",
        },
    ]


def test_build_context_numbers_refs():
    context, refs = build_context(_hits())
    assert "[S1] doc_id=A02" in context
    assert "pages=6" in context
    assert "[S2] doc_id=B01" in context
    assert "pages=无页码" in context
    assert refs[0]["ref"] == "S1"
    assert refs[1]["citable_page"] is False


def test_parse_valid_citations_and_pages():
    _, refs = build_context(_hits())
    result = parse_and_validate(
        "营收为 1688.38 亿元 [S1]，摘要见 [S2]。",
        refs,
        allowed_doc_ids={"A02", "B01"},
    )
    assert result.invalid_refs == []
    assert [c.ref for c in result.citations] == ["S1", "S2"]
    assert result.citations[0].pages == [6]
    assert result.citations[1].pages == []


def test_invalid_citation_is_stripped_and_recorded():
    _, refs = build_context(_hits())
    result = parse_and_validate("数字 [S99] 和 [S1]。", refs, allowed_doc_ids={"A02"})
    assert result.invalid_refs == ["S99"]
    assert [c.ref for c in result.citations] == ["S1"]
    assert "S99" not in result.cleaned_answer
    assert "[S1]" in result.cleaned_answer


def test_citation_outside_allowed_docs_rejected():
    _, refs = build_context(_hits())
    result = parse_and_validate("[S2] 和 [S1]", refs, allowed_doc_ids={"A02"})
    assert "S2" in result.invalid_refs
    assert [c.ref for c in result.citations] == ["S1"]


def test_multiple_refs_in_one_marker():
    _, refs = build_context(_hits())
    result = parse_and_validate("结论 [S1, S2]", refs)
    assert [c.ref for c in result.citations] == ["S1", "S2"]


def test_bracketed_double_marker_supported():
    _, refs = build_context(_hits())
    result = parse_and_validate("结论 [[S1]]", refs)
    assert [c.ref for c in result.citations] == ["S1"]
