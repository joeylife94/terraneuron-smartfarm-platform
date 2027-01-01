"""
Compare the default ChromaDB search with the OpenSearch hybrid search on real Korean
growing guides, from PDF file to search result.

compare_korean_search gives both systems the same ready-made passages. This script runs
each system's own ingestion on the same PDF files instead, so PDF text extraction and
chunk size are part of what is measured.

    python -m eval.compare_korean_pdfs download --pdfs /tmp/pdfs
    python -m eval.compare_korean_pdfs inspect --pdfs /tmp/pdfs
    OPENSEARCH_URL=http://localhost:9200 python -m eval.compare_korean_pdfs compare --pdfs /tmp/pdfs

The PDFs are public press releases and are not stored in this repository. Every number is
measured by the run; nothing is estimated.
"""
import argparse
import hashlib
import json
import logging
import re
import tempfile
import time
import unicodedata
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Set, Tuple

from src import korean_search_index as ksi
from src.ingest_knowledge import KnowledgeBaseIngester, load_pdf_pages
from src.ingest_korean_knowledge import split_pages
from src.rag_advisor import RAGAdvisor

DATA_PATH = Path(__file__).with_name("korean_growing_pdfs.json")
EVAL_ALIAS = "eval-ko-pdf"
TOP_K = 3  # what the service passes to the LLM
PROMPT_CHARS = 500  # CloudAdvisor cuts every chunk to this length

BASELINE = "chroma_minilm"
PROPOSED = "opensearch_hybrid"
LABELS = {
    BASELINE: "기존: Chroma + all-MiniLM-L6-v2",
    "bm25_nori": "키워드만 (nori)",
    "vector_e5": "벡터만 (multilingual-e5-small)",
    PROPOSED: "신규: 혼합 (nori + e5)",
}
KINDS = {"text": "본문에 답이 있는 질문", "table": "표에 답이 있는 질문"}

Location = Tuple[str, int]  # document ID, 1-based page


@dataclass(frozen=True)
class Found:
    """One search result. Identical text can come from more than one page."""

    content: str
    locations: FrozenSet[Location]


Search = Callable[[str], List[Found]]


def load_data() -> Dict[str, Any]:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def squash(text: str) -> str:
    """Drop whitespace and unify look-alike characters: PDF lines break in the middle of words"""
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", "", re.sub("[∼～〜˜]", "~", text))


def fetch(url: str, attempts: int = 4) -> bytes:
    """The site sometimes drops a connection, so wait and try again a few times"""
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read()
        except OSError:
            if attempt == attempts:
                raise
            time.sleep(10 * attempt)
    raise AssertionError("unreachable")


def download(data: Dict[str, Any], directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for document in data["documents"]:
        content = fetch(document["pdf_url"])
        digest = hashlib.sha256(content).hexdigest()
        if not content.startswith(b"%PDF"):
            raise RuntimeError(f"{document['id']}: not a PDF")
        if document.get("sha256", digest) != digest:
            raise RuntimeError(f"{document['id']}: the published file has changed, check the questions again")
        (directory / f"{document['id']}.pdf").write_bytes(content)
        print(f"{document['id']} {len(content)} bytes sha256={digest}")
        time.sleep(3)


def location_of(metadata: Dict[str, Any]) -> Location:
    return Path(metadata["source"]).stem, int(metadata["page"]) + 1


def inspect(data: Dict[str, Any], pages: List[Any]) -> Dict[str, Any]:
    """What text extraction gave us, and where each answer ended up"""
    text_of = {location_of(page.metadata): page.page_content for page in pages}
    squashed = {location: squash(text) for location, text in text_of.items()}
    answers = []
    for question in data["questions"]:
        for answer in question["answers"]:
            found = [p for (doc, p), text in squashed.items() if doc == answer["doc"] and squash(answer["evidence"]) in text]
            answers.append({"question": question["text"], **answer, "found_on": sorted(found)})
    documents = []
    for document in data["documents"]:
        own = {p: text for (doc, p), text in text_of.items() if doc == document["id"]}
        documents.append({
            "id": document["id"],
            "pages": len(own),
            "characters": sum(len(text) for text in own.values()),
            "pages_without_text": sorted(p for p, text in own.items() if len(squash(text)) < 50),
        })
    return {"documents": documents, "answers": answers}


def line_breaks(pages: List[Any]) -> Dict[str, int]:
    """Lines that end and continue in Hangul, by whether a space marks the word boundary"""
    hangul = "[가-힣]"
    text = "\n".join(page.page_content for page in pages)
    return {
        "with_space": len(re.findall(rf"{hangul} +\n *{hangul}", text)),
        "without_space": len(re.findall(rf"{hangul}\n{hangul}", text)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("download", "inspect"))
    parser.add_argument("--pdfs", type=Path, required=True)
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    data = load_data()
    if args.command == "download":
        download(data, args.pdfs)
        return
    pages = load_pdf_pages(args.pdfs, skip_unreadable=False)
    report = inspect(data, pages)
    for document in report["documents"]:
        print(json.dumps(document, ensure_ascii=False))
    for answer in report["answers"]:
        print(answer["found_on"], answer["doc"], "|", answer["evidence"])
    print(line_breaks(pages))
    # A few raw lines, to see what the line endings and table rows look like.
    for page in pages:
        if location_of(page.metadata) in {("strawberry-spring", 1), ("strawberry-spring", 3), ("ginseng-paddy", 3)}:
            print(location_of(page.metadata), [line[-25:] for line in page.page_content.split("\n")[8:22]])


if __name__ == "__main__":
    main()
