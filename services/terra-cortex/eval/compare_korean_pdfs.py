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
JOINED_ALIAS = "eval-ko-pdf-joined"
BROKEN_LINE = re.compile(r"(?<=[가-힣])\n(?=[가-힣])")
TOP_K = 3  # what the service passes to the LLM
PROMPT_CHARS = 500  # CloudAdvisor cuts every chunk to this length

BASELINE = "chroma_minilm"
PROPOSED = "opensearch_hybrid"
JOINED = "opensearch_hybrid_joined_lines"
LABELS = {
    BASELINE: "기존: Chroma + all-MiniLM-L6-v2",
    "bm25_nori": "키워드만 (nori)",
    "vector_e5": "벡터만 (multilingual-e5-small)",
    PROPOSED: "신규: 혼합 (nori + e5)",
    JOINED: "신규 + 끊긴 줄 잇기",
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


def fetch(url: str, attempts: int = 3) -> bytes:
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
        target = directory / f"{document['id']}.pdf"
        if target.exists():  # from an earlier run: do not ask the site again
            content = target.read_bytes()
        else:
            content = fetch(document["pdf_url"])
            time.sleep(5)
        digest = hashlib.sha256(content).hexdigest()
        if not content.startswith(b"%PDF"):
            raise RuntimeError(f"{document['id']}: not a PDF")
        if document.get("sha256", digest) != digest:
            raise RuntimeError(f"{document['id']}: the published file has changed, check the questions again")
        target.write_bytes(content)
        print(f"{document['id']} {len(content)} bytes sha256={digest}", flush=True)


def line_breaks(pages: List[Any]) -> Dict[str, int]:
    """
    Lines that end and continue in Hangul. These PDFs keep the space when a line ends
    between words, so a break without one is inside a word, a heading or a table row.
    """
    texts = [page.page_content for page in pages]
    return {
        "with_space": sum(len(re.findall(r"[가-힣] +\n *[가-힣]", text)) for text in texts),
        "without_space": sum(len(BROKEN_LINE.findall(text)) for text in texts),
    }


def join_broken_lines(page: Any) -> Any:
    """Candidate fix, measured but not used by the service: see docs/KOREAN_SEARCH.md"""
    return type(page)(page_content=BROKEN_LINE.sub("", page.page_content), metadata=page.metadata)


def location_of(metadata: Dict[str, Any]) -> Location:
    return Path(metadata["source"]).stem, int(metadata["page"]) + 1


def inspect(data: Dict[str, Any], pages: List[Any]) -> Dict[str, Any]:
    """What text extraction gave us, and where each answer ended up"""
    text_of = {location_of(page.metadata): page.page_content for page in pages}
    squashed = {location: squash(text) for location, text in text_of.items()}
    answers = []
    for question in data["questions"]:
        for answer in question["answers"]:
            evidence = squash(answer["evidence"])
            found = [p for (doc, p), text in squashed.items() if doc == answer["doc"] and evidence in text]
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
    return {"documents": documents, "answers": answers, "line_breaks": line_breaks(pages)}


def chroma_search(pages: List[Any], directory: str) -> Tuple[Search, int]:
    """The default path: 1000-character chunks in Chroma, read through RAGAdvisor"""
    ingester = KnowledgeBaseIngester(knowledge_base_path=directory, chroma_db_path=f"{directory}/chroma_db")
    chunks = ingester.chunk_documents(pages)
    ingester.create_vector_db(chunks)
    # RAGAdvisor returns text only, so look up which page the text came from.
    locations: Dict[str, Set[Location]] = defaultdict(set)
    for chunk in chunks:
        locations[chunk.page_content].add(location_of(chunk.metadata))
    advisor = RAGAdvisor(chroma_db_path=f"{directory}/chroma_db", top_k=TOP_K)
    if advisor.get_stats()["document_count"] != len(chunks):
        raise RuntimeError("Chroma baseline did not index every chunk")

    def search(query: str) -> List[Found]:
        return [Found(text, frozenset(locations[text])) for text in advisor.retrieve_context(query)]

    return search, len(chunks)


def opensearch_search(index: ksi.KoreanSearchIndex, mode: str) -> Search:
    def search(query: str) -> List[Found]:
        hits = index.search(query, top_k=TOP_K, mode=mode)
        return [Found(hit.content, frozenset({(Path(hit.source).stem, hit.page + 1)})) for hit in hits]

    return search


def judge(question: Dict[str, Any], results: List[Found]) -> Dict[str, Any]:
    """
    page_rank: 1-based rank of the first result from a page that has the answer, 0 for none.
    in_prompt: the answer sentence itself is in the text the LLM would be given.
    """
    pages = {(answer["doc"], answer["page"]) for answer in question["answers"]}
    evidence = [squash(answer["evidence"]) for answer in question["answers"]]
    prompt = [squash(found.content[:PROMPT_CHARS]) for found in results]
    return {
        "page_rank": next((rank for rank, found in enumerate(results, 1) if found.locations & pages), 0),
        "in_prompt": any(text in chunk for text in evidence for chunk in prompt),
    }


def summarize(judged: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "questions": len(judged),
        "page_at_1": sum(j["page_rank"] == 1 for j in judged),
        "page_at_3": sum(j["page_rank"] > 0 for j in judged),
        "in_prompt": sum(j["in_prompt"] for j in judged),
    }


def compare(data: Dict[str, Any], pages: List[Any], client: Any, embeddings: Any) -> Dict[str, Any]:
    questions = data["questions"]
    chunks = split_pages(pages)
    index = ksi.KoreanSearchIndex(client, embeddings, alias=EVAL_ALIAS)
    index.rebuild(chunks)
    joined = ksi.KoreanSearchIndex(client, embeddings, alias=JOINED_ALIAS)
    joined.rebuild(split_pages([join_broken_lines(page) for page in pages]))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        baseline, baseline_chunks = chroma_search(pages, directory)
        systems = {
            BASELINE: baseline,
            "bm25_nori": opensearch_search(index, "keyword"),
            "vector_e5": opensearch_search(index, "vector"),
            PROPOSED: opensearch_search(index, "hybrid"),
            JOINED: opensearch_search(joined, "hybrid"),
        }
        judged = {name: [judge(q, search(q["text"])) for q in questions] for name, search in systems.items()}
    return {
        "documents": len(data["documents"]),
        "pages": len(pages),
        "chunks": {BASELINE: baseline_chunks, PROPOSED: len(chunks)},
        "scores": {
            kind: {
                name: summarize([j for j, q in zip(results, questions) if kind in ("all", q["kind"])])
                for name, results in judged.items()
            }
            for kind in ("all", *KINDS)
        },
        "per_question": [
            {"question": q["text"], "kind": q["kind"], **{name: results[i] for name, results in judged.items()}}
            for i, q in enumerate(questions)
        ],
    }


def to_markdown(extraction: Dict[str, Any], result: Dict[str, Any]) -> str:
    blank = [f"{d['id']} {p}쪽" for d in extraction["documents"] for p in d["pages_without_text"]]
    lines = [
        f"### 실제 한국어 재배 PDF: 문서 {result['documents']}개, {result['pages']}쪽",
        "",
        f"청크: 기존 {result['chunks'][BASELINE]}개, 신규 {result['chunks'][PROPOSED]}개",
        f"글자가 거의 없는 쪽 {len(blank)}개: {', '.join(blank) or '없음'}",
        "",
    ]
    for kind, label in {"all": "전체", **KINDS}.items():
        scores = result["scores"][kind]
        total = next(iter(scores.values()))["questions"]
        lines += [
            f"**{label} ({total}문항)**",
            "",
            "| 방식 | 정답 쪽이 1위 | 정답 쪽이 3위 안 | 답 문장이 LLM까지 감 |",
            "|---|---:|---:|---:|",
        ]
        lines += [
            f"| {LABELS[name]} | "
            + " | ".join(f"{s[key]} ({s[key] / total:.0%})" for key in ("page_at_1", "page_at_3", "in_prompt"))
            + " |"
            for name, s in scores.items()
        ]
        lines.append("")
    lines += ["**신규 방식이 답 문장을 LLM까지 보내지 못한 질문**", ""]
    lines += [
        f"- {q['question']} (정답 쪽 순위: {q[PROPOSED]['page_rank'] or '3위 밖'})"
        for q in result["per_question"]
        if not q[PROPOSED]["in_prompt"]
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("download", "inspect", "compare"))
    parser.add_argument("--pdfs", type=Path, required=True, help="directory for the PDF files")
    parser.add_argument("--output", type=Path, default=Path("korean-pdf-results.json"))
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    data = load_data()
    if args.command == "download":
        download(data, args.pdfs)
        return

    pages = load_pdf_pages(args.pdfs, skip_unreadable=False)
    extraction = inspect(data, pages)
    if args.command == "inspect":
        for document in extraction["documents"]:
            print(json.dumps(document, ensure_ascii=False))
        for answer in extraction["answers"]:
            print(answer["found_on"], answer["doc"], "|", answer["evidence"])
        print(extraction["line_breaks"])
        return

    misplaced = [a for a in extraction["answers"] if a["page"] not in a["found_on"]]
    if misplaced:
        raise RuntimeError(f"answers not on their listed page: {misplaced}")
    result = compare(data, pages, ksi.create_client(timeout=60), ksi.E5Embeddings())
    report = json.dumps({"extraction": extraction, **result}, ensure_ascii=False, indent=2)
    args.output.write_text(report, encoding="utf-8")
    markdown = to_markdown(extraction, result)
    args.output.with_suffix(".md").write_text(markdown, encoding="utf-8")
    print(markdown)


if __name__ == "__main__":
    main()
