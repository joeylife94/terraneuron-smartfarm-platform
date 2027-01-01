"""Checks for the real-PDF comparison that need no download, model or server."""
from langchain_core.documents import Document

from eval import compare_korean_pdfs as pdfs
from eval.compare_korean_pdfs import Found


def page(doc, number, text):
    return Document(page_content=text, metadata={"source": f"/pdfs/{doc}.pdf", "page": number - 1})


QUESTION = {"text": "밤 온도는?", "kind": "text", "answers": [{"doc": "a", "page": 2, "evidence": "밤에는 15도 미만"}]}


def test_every_answer_points_to_a_listed_document_and_page():
    data = pdfs.load_data()
    documents = [d["id"] for d in data["documents"]]
    questions = [q["text"] for q in data["questions"]]

    assert len(set(documents)) == len(documents)
    assert len(set(questions)) == len(questions)
    for document in data["documents"]:
        assert document["pdf_url"].startswith("https://www.korea.kr/")
        assert len(document["sha256"]) == 64
    for question in data["questions"]:
        assert question["kind"] in pdfs.KINDS
        assert question["answers"]
        for answer in question["answers"]:
            assert answer["doc"] in documents
            assert answer["page"] >= 1


def test_answer_is_found_across_a_line_break_inside_a_word():
    data = {"documents": [{"id": "a"}], "questions": [QUESTION]}

    report = pdfs.inspect(data, [page("a", 1, "광 보도자료"), page("a", 2, "밤에\n는 15 도 미만" + "가" * 50)])

    assert report["answers"][0]["found_on"] == [2]
    assert report["documents"][0]["pages_without_text"] == [1]


def test_right_page_does_not_count_as_answered_when_the_answer_is_cut_off():
    hidden = "가" * pdfs.PROMPT_CHARS + "밤에는 15도 미만"
    results = [Found("다른 쪽", frozenset({("a", 1)})), Found(hidden, frozenset({("a", 2)}))]

    assert pdfs.judge(QUESTION, results) == {"page_rank": 2, "in_prompt": False}
    assert pdfs.judge(QUESTION, [Found("밤에는 15도\n미만", frozenset({("a", 2)}))]) == {"page_rank": 1, "in_prompt": True}
    assert pdfs.judge(QUESTION, results[:1]) == {"page_rank": 0, "in_prompt": False}


def test_only_breaks_without_a_space_are_joined():
    broken = page("a", 1, "온도를 떨\n어뜨릴 수 있다 \n환기한다.\n끝")

    assert pdfs.line_breaks([broken]) == {"with_space": 1, "without_space": 1}
    assert pdfs.join_broken_lines(broken).page_content == "온도를 떨어뜨릴 수 있다 \n환기한다.\n끝"
