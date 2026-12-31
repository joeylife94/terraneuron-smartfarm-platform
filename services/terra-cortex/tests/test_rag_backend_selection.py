"""RAG_BACKEND picks the search engine; without it nothing changes from the Chroma default."""
import pytest

from src import ingest_korean_knowledge, opensearch_advisor, rag_advisor


@pytest.fixture(autouse=True)
def fresh_singleton(monkeypatch):
    monkeypatch.setattr(rag_advisor, "_rag_advisor_instance", None)
    monkeypatch.delenv("RAG_BACKEND", raising=False)


def test_default_backend_is_still_chroma_with_the_same_query():
    advisor = rag_advisor.get_rag_advisor()

    assert isinstance(advisor, rag_advisor.RAGAdvisor)
    assert advisor.build_sensor_query("temperature", 35.0) == (
        "temperature anomaly 35.0 agricultural risk management best practices"
    )


def test_opensearch_backend_is_opt_in(monkeypatch):
    monkeypatch.setenv("RAG_BACKEND", "opensearch")
    monkeypatch.setenv("OPENSEARCH_URL", "http://127.0.0.1:9")

    assert isinstance(rag_advisor.get_rag_advisor(), opensearch_advisor.OpenSearchRAGAdvisor)


def test_unknown_backend_fails_loudly(monkeypatch):
    monkeypatch.setenv("RAG_BACKEND", "elastic")

    with pytest.raises(ValueError, match="elastic"):
        rag_advisor.get_rag_advisor()


def test_split_pages_keeps_chunks_within_the_prompt_limit_and_numbers_them():
    from langchain_core.documents import Document

    sentence = "토마토는 낮 기온이 높으면 꽃이 떨어진다. "
    pages = [
        Document(page_content=sentence * 40, metadata={"source": "/data/guide.pdf", "page": 3}),
        Document(page_content="  ", metadata={"source": "/data/guide.pdf", "page": 4}),
    ]

    chunks = ingest_korean_knowledge.split_pages(pages)

    assert len(chunks) > 1
    assert all(len(chunk.content) <= ingest_korean_knowledge.CHUNK_SIZE for chunk in chunks)
    assert [chunk.position for chunk in chunks] == list(range(len(chunks)))
    assert {(chunk.source, chunk.page) for chunk in chunks} == {("guide.pdf", 3)}


def test_unreadable_pdf_aborts_before_the_index_is_replaced(tmp_path, monkeypatch):
    from langchain_core.documents import Document

    from src import ingest_knowledge

    class Loader:
        def __init__(self, path):
            self.path = path

        def load(self):
            if self.path.endswith("broken.pdf"):
                raise ValueError("cannot parse")
            return [Document(page_content="토마토 고온 피해", metadata={"source": self.path, "page": 0})]

    class Index:
        rebuilt = False

        def rebuild(self, chunks):
            self.rebuilt = True

    monkeypatch.setattr(ingest_knowledge, "PyPDFLoader", Loader)
    (tmp_path / "good.pdf").touch()
    (tmp_path / "broken.pdf").touch()
    index = Index()

    with pytest.raises(ValueError, match="cannot parse"):
        ingest_korean_knowledge.ingest(index, tmp_path)
    assert index.rebuilt is False

    (tmp_path / "broken.pdf").unlink()
    assert ingest_korean_knowledge.ingest(index, tmp_path) == 1
    assert index.rebuilt is True
