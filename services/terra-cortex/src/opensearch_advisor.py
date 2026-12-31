"""
OpenSearch-backed RAG advisor for Korean documents

Drop-in alternative to RAGAdvisor (same attributes and methods used by CloudAdvisor).
Selected with RAG_BACKEND=opensearch; the default stays ChromaDB.
"""
import logging
from typing import List, Optional

from src.korean_search_index import (
    DEFAULT_ALIAS,
    EMBEDDING_MODEL,
    E5Embeddings,
    KoreanSearchIndex,
    create_client,
)

logger = logging.getLogger(__name__)

# Keyword search needs Korean words in the query to match Korean documents.
SENSOR_TERMS_KO = {
    "temperature": "온도",
    "humidity": "습도",
    "co2": "이산화탄소 CO2 농도",
    "soilMoisture": "토양 수분",
    "light": "광량 일사량",
}


class OpenSearchRAGAdvisor:
    """Retrieves Korean knowledge chunks with hybrid search"""

    def __init__(self, index: Optional[KoreanSearchIndex] = None, top_k: int = 3):
        self.top_k = top_k
        self.index = index
        self.enabled = False

        try:
            if self.index is None:
                client = create_client()
                # Check the server before spending time on loading the model.
                client.info()
                self.index = KoreanSearchIndex(client, E5Embeddings())

            count = self.index.count()
            if count == 0:
                logger.warning(f"⚠️ OpenSearch index '{self.index.alias}' is missing or empty")
                logger.warning("   Run ingestion first: python -m src.ingest_korean_knowledge")
                return
            logger.info(f"✅ OpenSearch RAG Advisor enabled: {count} chunks")
            self.enabled = True
        except Exception as e:
            logger.error(f"❌ Failed to initialize OpenSearch RAG Advisor: {e}", exc_info=True)

    def build_sensor_query(self, sensor_type: str, sensor_value: float) -> str:
        """Korean search query for an anomalous sensor reading"""
        term = SENSOR_TERMS_KO.get(sensor_type, sensor_type)
        return f"{term} 이상 {sensor_value} 작물 피해 원인과 관리 대책"

    def retrieve_context(self, query: str) -> List[str]:
        """Return the top_k chunk texts, or an empty list when search is unavailable"""
        if not self.enabled:
            return []
        try:
            return [hit.content for hit in self.index.search(query, top_k=self.top_k)]
        except Exception as e:
            logger.error(f"❌ OpenSearch retrieval failed: {e}", exc_info=True)
            return []

    def get_stats(self) -> dict:
        """Get RAG advisor statistics"""
        count = 0
        if self.enabled:
            try:
                count = self.index.count()
            except Exception as e:
                logger.warning(f"⚠️ OpenSearch count failed: {e}")
        return {
            "enabled": self.enabled,
            "backend": "opensearch",
            "index_alias": self.index.alias if self.index else DEFAULT_ALIAS,
            "embedding_model": EMBEDDING_MODEL,
            "top_k": self.top_k,
            "document_count": count,
        }
