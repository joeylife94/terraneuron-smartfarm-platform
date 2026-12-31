"""
Korean hybrid search index (OpenSearch)

Defines the index mapping, the search pipeline and the read/write operations for
Korean knowledge chunks. Two retrievers run in one request and their scores are combined:

  1. BM25 over text analyzed with the nori (Korean morphological) analyzer
  2. k-NN over multilingual sentence embeddings

Design notes and measured results: docs/KOREAN_SEARCH.md
"""
import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol, Sequence

from opensearchpy import OpenSearch, helpers

logger = logging.getLogger(__name__)

DEFAULT_ALIAS = "agri-knowledge-ko"
SEARCH_PIPELINE = "agri-knowledge-ko-hybrid"
EMBEDDING_MODEL = "intfloat/multilingual-e5-small"
EMBEDDING_DIMENSION = 384

# Each retriever contributes this many candidates before fusion. It is larger than
# top_k so a chunk ranked low by one retriever can still be lifted by the other.
CANDIDATES = 50
# Equal weights, not tuned: there are no real user questions to tune them on yet.
KEYWORD_WEIGHT, VECTOR_WEIGHT = 0.5, 0.5

SEARCH_MODES = ("hybrid", "keyword", "vector")


class EmbeddingFunction(Protocol):
    """The two methods this module needs from an embedding model"""

    def embed_documents(self, texts: List[str]) -> List[List[float]]: ...

    def embed_query(self, text: str) -> List[float]: ...


class E5Embeddings:
    """
    multilingual-e5 embeddings.

    The model was trained with "query: " / "passage: " prefixes and loses accuracy
    without them, so the prefixes live here and callers cannot forget them.
    """

    def __init__(self, model_name: str = EMBEDDING_MODEL):
        from langchain_community.embeddings import HuggingFaceEmbeddings

        self._model = HuggingFaceEmbeddings(
            model_name=model_name,
            model_kwargs={"device": "cpu"},
            encode_kwargs={"normalize_embeddings": True},
        )

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        return self._model.embed_documents([f"passage: {text}" for text in texts])

    def embed_query(self, text: str) -> List[float]:
        return self.embed_queries([text])[0]

    def embed_queries(self, texts: List[str]) -> List[List[float]]:
        """Batch version of embed_query, used by the evaluation"""
        return self._model.embed_documents([f"query: {text}" for text in texts])


@dataclass(frozen=True)
class KnowledgeChunk:
    """One searchable piece of a source document"""

    content: str
    source: str
    page: int = 0
    position: int = 0

    @property
    def chunk_id(self) -> str:
        """Same input, same ID: a retried bulk request overwrites instead of duplicating"""
        key = f"{self.source}|{self.page}|{self.position}|{self.content}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class SearchHit:
    """One search result"""

    chunk_id: str
    content: str
    source: str
    page: int
    score: float


def index_body(dimension: int = EMBEDDING_DIMENSION) -> Dict[str, Any]:
    """Index settings and mapping"""
    return {
        "settings": {
            "index": {
                "knn": True,
                # One shard: the knowledge base is thousands of chunks, not millions,
                # and BM25 statistics stay exact when they are not split across shards.
                "number_of_shards": 1,
                "number_of_replicas": 0,
            },
            "analysis": {
                "tokenizer": {
                    "ko_tokenizer": {
                        "type": "nori_tokenizer",
                        # "토양수분" is indexed as 토양 + 수분, so it matches "토양의 수분".
                        "decompound_mode": "discard",
                    }
                },
                "analyzer": {
                    "ko_text": {
                        "type": "custom",
                        "tokenizer": "ko_tokenizer",
                        "filter": [
                            "nori_part_of_speech",  # drops particles and endings (은/는/이/가/을/를 ...)
                            "nori_readingform",  # Hanja -> Hangul
                            "lowercase",  # EC, pH, CO2
                        ],
                    }
                },
            },
        },
        "mappings": {
            # A misspelled field fails the write instead of silently creating a new field.
            "dynamic": "strict",
            "properties": {
                "content": {"type": "text", "analyzer": "ko_text"},
                "source": {"type": "keyword"},
                "page": {"type": "integer"},
                "position": {"type": "integer"},
                "embedding": {
                    "type": "knn_vector",
                    "dimension": dimension,
                    "method": {
                        "name": "hnsw",
                        "engine": "lucene",
                        "space_type": "cosinesimil",
                    },
                },
            },
        },
    }


def hybrid_pipeline_body() -> Dict[str, Any]:
    """
    Search pipeline that combines the two result lists.

    BM25 scores are unbounded and cosine scores are not, so each list is first scaled
    to 0..1 (min-max) and then averaged. Rank fusion (RRF) was measured as the
    alternative and did not do better on either test set, see docs/KOREAN_SEARCH.md.
    """
    return {
        "description": "Min-max normalized average of nori BM25 and k-NN scores",
        "phase_results_processors": [
            {
                "normalization-processor": {
                    "normalization": {"technique": "min_max"},
                    "combination": {
                        "technique": "arithmetic_mean",
                        "parameters": {"weights": [KEYWORD_WEIGHT, VECTOR_WEIGHT]},
                    },
                }
            }
        ],
    }


def create_client(timeout: int = 3) -> OpenSearch:
    """
    Create a client from OPENSEARCH_URL / OPENSEARCH_USERNAME / OPENSEARCH_PASSWORD

    Args:
        timeout: Seconds per request. The default is short because retrieval runs in
            the anomaly path: give up quickly and answer without RAG. Ingestion passes more.
    """
    username = os.getenv("OPENSEARCH_USERNAME")
    password = os.getenv("OPENSEARCH_PASSWORD")
    return OpenSearch(
        hosts=[os.getenv("OPENSEARCH_URL", "http://localhost:9200")],
        http_auth=(username, password) if username and password else None,
        timeout=timeout,
        max_retries=0,
    )


class KoreanSearchIndex:
    """Reads and writes Korean knowledge chunks through one stable alias"""

    def __init__(
        self,
        client: OpenSearch,
        embeddings: EmbeddingFunction,
        alias: str = DEFAULT_ALIAS,
    ):
        self.client = client
        self.embeddings = embeddings
        self.alias = alias

    def rebuild(self, chunks: Sequence[KnowledgeChunk]) -> str:
        """
        Build a new index and switch the alias to it (blue/green).

        Searches keep hitting the old index until the new one is complete. If any
        step before the switch fails, the half-built index is removed and the alias
        is left alone.

        Returns:
            Name of the new index
        """
        if not chunks:
            raise ValueError("refusing to replace the index with zero chunks")

        unique = {chunk.chunk_id: chunk for chunk in chunks}
        index_name = f"{self.alias}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"

        self.client.search_pipeline.put(id=SEARCH_PIPELINE, body=hybrid_pipeline_body())
        self.client.indices.create(index=index_name, body=index_body())
        try:
            self._write(index_name, list(unique.values()))
            indexed = self.client.count(index=index_name)["count"]
            if indexed != len(unique):
                raise RuntimeError(f"indexed {indexed} of {len(unique)} chunks")
            self._switch_alias(index_name)
        except Exception:
            self.client.indices.delete(index=index_name, params={"ignore_unavailable": "true"})
            raise

        logger.info(f"✅ {self.alias} -> {index_name} ({len(unique)} chunks)")
        return index_name

    def _write(self, index_name: str, chunks: List[KnowledgeChunk]) -> None:
        vectors = self.embeddings.embed_documents([chunk.content for chunk in chunks])
        actions = (
            {
                "_index": index_name,
                "_id": chunk.chunk_id,
                "_source": {
                    "content": chunk.content,
                    "source": chunk.source,
                    "page": chunk.page,
                    "position": chunk.position,
                    "embedding": vector,
                },
            }
            for chunk, vector in zip(chunks, vectors)
        )
        helpers.bulk(self.client, actions, chunk_size=200, request_timeout=60)
        self.client.indices.refresh(index=index_name)

    def _switch_alias(self, index_name: str) -> None:
        previous: List[str] = []
        if self.client.indices.exists_alias(name=self.alias):
            previous = list(self.client.indices.get_alias(name=self.alias))
        # All actions in one request are applied atomically.
        self.client.indices.update_aliases(
            body={
                "actions": [
                    {"add": {"index": index_name, "alias": self.alias}},
                    *({"remove_index": {"index": name}} for name in previous),
                ]
            }
        )

    def count(self) -> int:
        """Number of searchable chunks, 0 when the alias does not exist yet"""
        if not self.client.indices.exists_alias(name=self.alias):
            return 0
        return self.client.count(index=self.alias)["count"]

    def search(self, query: str, top_k: int = 3, mode: str = "hybrid") -> List[SearchHit]:
        """
        Search Korean chunks

        Args:
            query: Search text
            top_k: Number of results
            mode: "hybrid" (default), or "keyword" / "vector" to run one retriever alone
        """
        if mode not in SEARCH_MODES:
            raise ValueError(f"unsupported mode '{mode}'; expected one of: {', '.join(SEARCH_MODES)}")
        if not query.strip():
            return []

        params: Optional[Dict[str, str]] = {"search_pipeline": SEARCH_PIPELINE} if mode == "hybrid" else None
        response = self.client.search(
            index=self.alias,
            body={
                "size": top_k,
                "_source": {"excludes": ["embedding"]},
                "query": self._query(query, mode, max(CANDIDATES, top_k)),
            },
            params=params,
        )
        return [
            SearchHit(
                chunk_id=hit["_id"],
                content=hit["_source"]["content"],
                source=hit["_source"]["source"],
                page=hit["_source"]["page"],
                score=hit["_score"],
            )
            for hit in response["hits"]["hits"]
        ]

    def _query(self, query: str, mode: str, candidates: int) -> Dict[str, Any]:
        keyword = {"match": {"content": {"query": query}}}
        if mode == "keyword":
            return keyword
        vector = {"knn": {"embedding": {"vector": self.embeddings.embed_query(query), "k": candidates}}}
        if mode == "vector":
            return vector
        # Same order as the weights in hybrid_pipeline_body().
        return {"hybrid": {"pagination_depth": candidates, "queries": [keyword, vector]}}
