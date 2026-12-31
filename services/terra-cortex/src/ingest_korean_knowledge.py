"""
Korean Knowledge Base Ingestion Script
Loads the same PDFs as src.ingest_knowledge and writes them to OpenSearch
"""
import logging
import os
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

from langchain.text_splitter import RecursiveCharacterTextSplitter

from src.ingest_knowledge import load_pdf_pages
from src.korean_search_index import E5Embeddings, KnowledgeChunk, KoreanSearchIndex, create_client

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# CloudAdvisor puts only the first 500 characters of each chunk in the prompt, so
# a longer chunk could be found for text that the LLM then never sees.
CHUNK_SIZE = 500
CHUNK_OVERLAP = 100


def split_pages(pages: List) -> List[KnowledgeChunk]:
    """Split PDF pages into chunks, preferring paragraph and sentence boundaries"""
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=CHUNK_SIZE,
        chunk_overlap=CHUNK_OVERLAP,
        separators=["\n\n", "\n", ". ", "? ", "! ", " ", ""],
    )
    chunks: List[KnowledgeChunk] = []
    positions: Dict[Tuple[str, int], int] = defaultdict(int)
    for piece in splitter.split_documents(pages):
        content = piece.page_content.strip()
        if not content:
            continue
        source = Path(piece.metadata.get("source", "unknown")).name
        page = int(piece.metadata.get("page", 0))
        chunks.append(KnowledgeChunk(content, source, page, positions[(source, page)]))
        positions[(source, page)] += 1
    return chunks


def ingest(index: KoreanSearchIndex, knowledge_base_path: Path) -> int:
    """
    Rebuild the index from every PDF in the directory

    An unreadable PDF aborts the run before the index is touched. The rebuild replaces
    the whole index, so skipping the file would remove its previously indexed chunks.

    Returns:
        Number of chunks written, 0 when there was nothing to index
    """
    chunks = split_pages(load_pdf_pages(knowledge_base_path, skip_unreadable=False))
    if not chunks:
        return 0
    index.rebuild(chunks)
    return len(chunks)


def main() -> None:
    """Run the ingestion script"""
    path = Path(os.getenv("KNOWLEDGE_BASE_PATH", "/app/data/knowledge_base"))
    count = ingest(KoreanSearchIndex(create_client(timeout=30), E5Embeddings()), path)
    if count == 0:
        logger.error(f"❌ No text found. Place PDF files in {path}")
        raise SystemExit(1)
    logger.info(f"✅ Ingestion complete: {count} chunks. Restart terra-cortex to enable the index.")


if __name__ == "__main__":
    main()
