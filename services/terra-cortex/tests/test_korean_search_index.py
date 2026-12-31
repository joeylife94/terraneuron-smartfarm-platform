"""Unit tests for the Korean search index, without an OpenSearch server or model download."""
import pytest

from src import korean_search_index as ksi
from src.korean_search_index import KnowledgeChunk, KoreanSearchIndex
from src.opensearch_advisor import OpenSearchRAGAdvisor


class FakeEmbeddings:
    def embed_documents(self, texts):
        return [[float(len(text))] * 3 for text in texts]

    def embed_query(self, text):
        return [float(len(text))] * 3


class FakeIndices:
    def __init__(self, server):
        self.server = server

    def create(self, index, body):
        self.server.indexes[index] = {}

    def delete(self, index, params=None):
        self.server.indexes.pop(index, None)

    def refresh(self, index):
        pass

    def exists_alias(self, name):
        return name in self.server.aliases

    def get_alias(self, name):
        return {self.server.aliases[name]: {}}

    def update_aliases(self, body):
        self.server.alias_requests.append(body["actions"])
        for action in body["actions"]:
            if "add" in action:
                self.server.aliases[action["add"]["alias"]] = action["add"]["index"]
            if "remove_index" in action:
                self.server.indexes.pop(action["remove_index"]["index"])


class FakePipelines:
    def __init__(self, server):
        self.server = server

    def put(self, id, body):
        self.server.pipelines[id] = body


class FakeOpenSearch:
    """Keeps just enough state to observe index builds and alias switches"""

    def __init__(self):
        self.indexes, self.aliases, self.pipelines = {}, {}, {}
        self.alias_requests, self.searches = [], []
        self.indices = FakeIndices(self)
        self.search_pipeline = FakePipelines(self)
        self.hits = []

    def count(self, index):
        return {"count": len(self.indexes[self.aliases.get(index, index)])}

    def search(self, index, body, params=None):
        self.searches.append({"index": index, "body": body, "params": params})
        return {"hits": {"hits": self.hits}}


@pytest.fixture
def server(monkeypatch):
    fake = FakeOpenSearch()

    def bulk(client, actions, **kwargs):
        for action in actions:
            client.indexes[action["_index"]][action["_id"]] = action["_source"]

    monkeypatch.setattr(ksi.helpers, "bulk", bulk)
    return fake


@pytest.fixture
def index(server):
    return KoreanSearchIndex(server, FakeEmbeddings())


CHUNKS = [
    KnowledgeChunk("토마토 고온 피해", "guide.pdf", page=1, position=0),
    KnowledgeChunk("딸기 흰가루병", "guide.pdf", page=1, position=1),
]


def test_mapping_uses_nori_for_text_and_matches_the_embedding_model_size():
    body = ksi.index_body()
    properties = body["mappings"]["properties"]

    assert properties["content"]["analyzer"] == "ko_text"
    assert body["settings"]["analysis"]["tokenizer"]["ko_tokenizer"]["type"] == "nori_tokenizer"
    assert properties["embedding"]["dimension"] == 384
    assert body["mappings"]["dynamic"] == "strict"


def test_rebuild_indexes_every_chunk_then_points_the_alias_at_the_new_index(server, index):
    name = index.rebuild(CHUNKS)

    assert server.aliases == {ksi.DEFAULT_ALIAS: name}
    assert index.count() == 2
    assert ksi.SEARCH_PIPELINE in server.pipelines
    stored = server.indexes[name][CHUNKS[0].chunk_id]
    assert stored["content"] == "토마토 고온 피해"
    # Every written field exists in the strict mapping.
    assert set(stored) == set(ksi.index_body()["mappings"]["properties"])


def test_second_rebuild_replaces_the_old_index_in_one_atomic_request(server, index):
    first = index.rebuild(CHUNKS)
    second = index.rebuild(CHUNKS[:1])

    assert list(server.indexes) == [second]
    assert server.alias_requests[-1] == [
        {"add": {"index": second, "alias": ksi.DEFAULT_ALIAS}},
        {"remove_index": {"index": first}},
    ]
    assert index.count() == 1


def test_failed_rebuild_keeps_the_current_index_searchable(server, index, monkeypatch):
    current = index.rebuild(CHUNKS)

    def broken_bulk(client, actions, **kwargs):
        raise ConnectionError("lost connection")

    monkeypatch.setattr(ksi.helpers, "bulk", broken_bulk)
    with pytest.raises(ConnectionError):
        index.rebuild(CHUNKS[:1])

    assert server.aliases == {ksi.DEFAULT_ALIAS: current}
    assert list(server.indexes) == [current]


def test_incomplete_write_does_not_go_live(server, index, monkeypatch):
    monkeypatch.setattr(ksi.helpers, "bulk", lambda client, actions, **kwargs: None)

    with pytest.raises(RuntimeError, match="indexed 0 of 2"):
        index.rebuild(CHUNKS)

    assert server.aliases == {}
    assert server.indexes == {}


def test_empty_rebuild_is_refused(server, index):
    current = index.rebuild(CHUNKS)

    with pytest.raises(ValueError):
        index.rebuild([])

    assert server.aliases == {ksi.DEFAULT_ALIAS: current}


def test_hybrid_search_sends_both_queries_through_the_hybrid_pipeline(server, index):
    server.hits = [
        {"_id": "a", "_score": 0.03, "_source": {"content": "본문", "source": "guide.pdf", "page": 2}}
    ]

    hits = index.search("토마토 고온", top_k=3)

    request = server.searches[0]
    assert request["index"] == ksi.DEFAULT_ALIAS
    assert request["params"] == {"search_pipeline": ksi.SEARCH_PIPELINE}
    keyword, vector = request["body"]["query"]["hybrid"]["queries"]
    assert keyword == {"match": {"content": {"query": "토마토 고온"}}}
    assert vector["knn"]["embedding"]["k"] == ksi.CANDIDATES
    assert [(hit.content, hit.source, hit.page) for hit in hits] == [("본문", "guide.pdf", 2)]


def test_blank_query_returns_nothing_and_unknown_mode_is_rejected(server, index):
    assert index.search("   ") == []
    assert server.searches == []
    with pytest.raises(ValueError, match="unsupported mode"):
        index.search("토마토", mode="fuzzy")


def test_advisor_returns_chunk_texts(server, index):
    index.rebuild(CHUNKS)
    server.hits = [
        {"_id": "a", "_score": 0.03, "_source": {"content": "본문", "source": "guide.pdf", "page": 0}}
    ]

    advisor = OpenSearchRAGAdvisor(index)

    assert advisor.enabled
    assert advisor.get_stats()["document_count"] == 2
    assert advisor.retrieve_context(advisor.build_sensor_query("temperature", 35.0)) == ["본문"]
    assert "온도" in server.searches[0]["body"]["query"]["hybrid"]["queries"][0]["match"]["content"]["query"]


def test_advisor_is_disabled_before_ingestion(index):
    advisor = OpenSearchRAGAdvisor(index)

    assert advisor.enabled is False
    assert advisor.retrieve_context("토마토") == []


def test_advisor_degrades_to_no_context_when_the_server_fails(server, index, monkeypatch):
    index.rebuild(CHUNKS)
    advisor = OpenSearchRAGAdvisor(index)

    def down(**kwargs):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(server, "search", down)

    assert advisor.retrieve_context("토마토") == []


def test_advisor_is_disabled_when_the_server_is_unreachable(monkeypatch):
    monkeypatch.setenv("OPENSEARCH_URL", "http://127.0.0.1:9")

    advisor = OpenSearchRAGAdvisor()

    assert advisor.enabled is False
    assert advisor.get_stats()["document_count"] == 0
