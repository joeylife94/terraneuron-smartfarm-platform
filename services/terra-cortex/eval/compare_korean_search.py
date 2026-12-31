"""
Compare the default ChromaDB search with the OpenSearch hybrid search on Korean questions.

Both systems get the same passages (one passage = one chunk) and the same questions, so
the result shows the search difference only, not a chunking difference.

    OPENSEARCH_URL=http://localhost:9200 python -m eval.compare_korean_search \
        --korquad KorQuAD_v1.0_dev.json --squad dev-v1.1.json --output results.json

Needs a running OpenSearch with the analysis-nori plugin. Every number is measured by
this run; nothing is estimated.
"""
import argparse
import copy
import json
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from langchain_core.documents import Document

from src import korean_search_index as ksi
from src.ingest_knowledge import KnowledgeBaseIngester
from src.rag_advisor import RAGAdvisor

SAMPLE_PATH = Path(__file__).with_name("smartfarm_sample_ko.json")
TOP_K = 10
EVAL_ALIAS = "eval-ko"
STANDARD_ALIAS = "eval-ko-standard"
RRF_PIPELINE = "eval-ko-rrf"

BASELINE = "chroma_minilm"
PROPOSED = "opensearch_hybrid"
LABELS = {
    BASELINE: "기존: Chroma + all-MiniLM-L6-v2",
    "bm25_standard": "키워드만 (기본 분석기)",
    "bm25_nori": "키워드만 (nori)",
    "vector_e5": "벡터만 (multilingual-e5-small)",
    "opensearch_hybrid_rrf": "혼합 (RRF)",
    PROPOSED: "신규: 혼합 (nori + e5, 점수 정규화 5:5)",
}

SAMPLE_KINDS = ("keyword", "paraphrase")

# Returns passage texts, best first.
Search = Callable[[str], List[str]]


@dataclass
class Dataset:
    """Passages and questions; relevant passages are referenced by ID"""

    name: str
    passages: Dict[str, str]
    queries: List[Dict[str, str]]  # text, relevant, kind


def load_sample() -> Dataset:
    data = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    return Dataset("smartfarm_sample", {p["id"]: p["text"] for p in data["passages"]}, data["queries"])


def load_squad_format(path: Path, name: str, max_passages: Optional[int] = None) -> Dataset:
    """
    KorQuAD 1.0 or SQuAD 1.1: the paragraph a question was written for is its only
    relevant passage. Whole articles are read until max_passages is reached.
    """
    ids: Dict[str, str] = {}
    queries = []
    for article in json.loads(path.read_text(encoding="utf-8"))["data"]:
        if max_passages is not None and len(ids) >= max_passages:
            break
        for paragraph in article["paragraphs"]:
            passage_id = ids.setdefault(paragraph["context"], f"p{len(ids)}")
            for qa in paragraph["qas"]:
                queries.append({"text": qa["question"], "relevant": passage_id, "kind": name})
    return Dataset(name, {passage_id: text for text, passage_id in ids.items()}, queries)


def rank_of(relevant_text: str, results: List[str]) -> int:
    """1-based rank of the relevant passage, 0 when it is not in the results"""
    return results.index(relevant_text) + 1 if relevant_text in results else 0


def ranks_of(dataset: Dataset, search: Search) -> List[int]:
    return [rank_of(dataset.passages[q["relevant"]], search(q["text"])) for q in dataset.queries]


def summarize(ranks: List[int]) -> Dict[str, float]:
    total = len(ranks)
    return {
        "questions": total,
        "recall_at_1": sum(1 for r in ranks if r == 1) / total,
        "recall_at_3": sum(1 for r in ranks if 1 <= r <= 3) / total,
        "mrr_at_10": sum(1 / r for r in ranks if 1 <= r <= 10) / total,
    }


def head_to_head(old: List[int], new: List[int], k: int = 3) -> Dict[str, int]:
    """Per-question outcome: did each system put the relevant passage in the top k?"""
    pairs = [(1 <= o <= k, 1 <= n <= k) for o, n in zip(old, new)]
    return {
        "both": pairs.count((True, True)),
        "only_old": pairs.count((True, False)),
        "only_new": pairs.count((False, True)),
        "neither": pairs.count((False, False)),
    }


def chroma_search(passages: Dict[str, str], directory: str) -> Search:
    """The default path, through the same ingester and advisor classes the service runs"""
    ingester = KnowledgeBaseIngester(knowledge_base_path=directory, chroma_db_path=f"{directory}/chroma_db")
    ingester.create_vector_db(
        [Document(page_content=text, metadata={"source": passage_id}) for passage_id, text in passages.items()]
    )
    advisor = RAGAdvisor(chroma_db_path=f"{directory}/chroma_db", top_k=TOP_K)
    if advisor.get_stats()["document_count"] != len(passages):
        raise RuntimeError("Chroma baseline did not index every passage")
    return advisor.retrieve_context


class PrecomputedQueries:
    """Embeds all questions once, in batches, so three systems do not each embed them again"""

    def __init__(self, embeddings: ksi.E5Embeddings, questions: List[str]):
        self.embed_documents = embeddings.embed_documents
        self._vectors = dict(zip(questions, embeddings.embed_queries(questions)))

    def embed_query(self, text: str) -> List[float]:
        return self._vectors[text]


def build_index(client: Any, embeddings: Any, passages: Dict[str, str], alias: str) -> ksi.KoreanSearchIndex:
    index = ksi.KoreanSearchIndex(client, embeddings, alias=alias)
    index.rebuild([ksi.KnowledgeChunk(text, passage_id) for passage_id, text in passages.items()])
    return index


def build_standard_analyzer_index(client: Any, passages: Dict[str, str]) -> None:
    """Same settings, but the content field uses the language-neutral default analyzer"""
    body = copy.deepcopy(ksi.index_body())
    body["mappings"]["properties"] = {"content": {"type": "text", "analyzer": "standard"}}
    client.indices.delete(index=STANDARD_ALIAS, params={"ignore_unavailable": "true"})
    client.indices.create(index=STANDARD_ALIAS, body=body)
    actions = [{"_index": STANDARD_ALIAS, "_id": i, "_source": {"content": t}} for i, t in passages.items()]
    ksi.helpers.bulk(client, actions)
    client.indices.refresh(index=STANDARD_ALIAS)


def standard_search(client: Any) -> Search:
    def search(query: str) -> List[str]:
        body = {"size": TOP_K, "query": {"match": {"content": {"query": query}}}}
        hits = client.search(index=STANDARD_ALIAS, body=body)["hits"]["hits"]
        return [hit["_source"]["content"] for hit in hits]

    return search


def rrf_search(client: Any, index: ksi.KoreanSearchIndex) -> Search:
    """Alternative fusion: reciprocal rank fusion with OpenSearch's default constant"""
    client.search_pipeline.put(
        id=RRF_PIPELINE,
        body={
            "phase_results_processors": [
                {"score-ranker-processor": {"combination": {"technique": "rrf", "rank_constant": 60}}}
            ]
        },
    )

    def search(query: str) -> List[str]:
        body = {"size": TOP_K, "query": index._query(query, "hybrid", ksi.CANDIDATES)}
        response = client.search(index=index.alias, body=body, params={"search_pipeline": RRF_PIPELINE})
        return [hit["_source"]["content"] for hit in response["hits"]["hits"]]

    return search


def mode_search(index: ksi.KoreanSearchIndex, mode: str) -> Search:
    return lambda query: [hit.content for hit in index.search(query, top_k=TOP_K, mode=mode)]


def evaluate(dataset: Dataset, client: Any, embeddings: Any) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        cached = PrecomputedQueries(embeddings, [q["text"] for q in dataset.queries])
        index = build_index(client, cached, dataset.passages, EVAL_ALIAS)
        build_standard_analyzer_index(client, dataset.passages)
        systems: Dict[str, Search] = {
            BASELINE: chroma_search(dataset.passages, directory),
            "bm25_standard": standard_search(client),
            "bm25_nori": mode_search(index, "keyword"),
            "vector_e5": mode_search(index, "vector"),
            "opensearch_hybrid_rrf": rrf_search(client, index),
            PROPOSED: mode_search(index, "hybrid"),
        }
        ranks = {name: ranks_of(dataset, search) for name, search in systems.items()}

    kinds = sorted({q["kind"] for q in dataset.queries})
    return {
        "passages": len(dataset.passages),
        "questions": len(dataset.queries),
        "overall": {name: summarize(r) for name, r in ranks.items()},
        "by_kind": {
            kind: {
                name: summarize([r for r, q in zip(values, dataset.queries) if q["kind"] == kind])
                for name, values in ranks.items()
            }
            for kind in kinds
        },
        "head_to_head_top3": head_to_head(ranks[BASELINE], ranks[PROPOSED]),
        # Question text is written out for our own sample only, not for third-party data.
        "missed_by_proposed_top3": [
            {"question": q["text"], "relevant": q["relevant"], "rank": r}
            for q, r in zip(dataset.queries, ranks[PROPOSED])
            if q["kind"] in SAMPLE_KINDS and not 1 <= r <= 3
        ],
    }


def baseline_control(dataset: Dataset) -> Dict[str, float]:
    """The existing search on English questions, to show that a low Korean score is not a broken setup"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        scores = summarize(ranks_of(dataset, chroma_search(dataset.passages, directory)))
    return {"passages": len(dataset.passages), **scores}


def analyzer_samples(client: Any) -> List[Tuple[str, List[str], List[str]]]:
    """How each analyzer splits the same text"""
    texts = ["토양수분이 낮습니다", "토양의 수분을", "잿빛곰팡이병", "배꼽썩음과", "흰가루병에 걸린 딸기", "EC와 pH", "일사비례 관수"]

    def tokens(index: str, analyzer: str, text: str) -> List[str]:
        body = {"analyzer": analyzer, "text": text}
        return [t["token"] for t in client.indices.analyze(index=index, body=body)["tokens"]]

    return [(t, tokens(STANDARD_ALIAS, "standard", t), tokens(EVAL_ALIAS, "ko_text", t)) for t in texts]


def to_markdown(results: Dict[str, Any]) -> str:
    lines = []
    for name, result in results["datasets"].items():
        lines += [f"### {name}: 문서 {result['passages']}개, 질문 {result['questions']}개", ""]
        groups = {"전체": result["overall"]}
        if len(result["by_kind"]) > 1:
            groups.update(result["by_kind"])
        for group, scores in groups.items():
            count = next(iter(scores.values()))["questions"]
            lines += [f"**{group} ({count}문항)**", "", "| 방식 | Recall@1 | Recall@3 | MRR@10 |", "|---|---:|---:|---:|"]
            lines += [
                f"| {LABELS[system]} | {s['recall_at_1']:.3f} | {s['recall_at_3']:.3f} | {s['mrr_at_10']:.3f} |"
                for system, s in scores.items()
            ]
            lines.append("")
        h = result["head_to_head_top3"]
        lines += [
            f"상위 3개 기준 문항별 비교: 둘 다 찾음 {h['both']}, 기존만 찾음 {h['only_old']}, "
            f"신규만 찾음 {h['only_new']}, 둘 다 못 찾음 {h['neither']}",
            "",
        ]
    control = results.get("english_control")
    if control:
        lines += [
            f"### 대조군: 기존 방식에 영어(SQuAD 1.1) 문서 {control['passages']}개, 질문 {control['questions']}개",
            "",
            f"Recall@1 {control['recall_at_1']:.3f}, Recall@3 {control['recall_at_3']:.3f}, "
            f"MRR@10 {control['mrr_at_10']:.3f}",
            "",
        ]
    lines += ["### 분석기 비교", "", "| 입력 | 기본 분석기 | nori |", "|---|---|---|"]
    lines += [f"| {t} | {' / '.join(a)} | {' / '.join(b)} |" for t, a, b in results["analyzer_samples"]]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--korquad", type=Path, help="path to KorQuAD_v1.0_dev.json (not included in this repository)")
    parser.add_argument("--squad", type=Path, help="path to SQuAD dev-v1.1.json, for the English control")
    parser.add_argument("--output", type=Path, default=Path("korean-search-results.json"))
    args = parser.parse_args()

    logging.disable(logging.WARNING)
    client = ksi.create_client(timeout=60)
    embeddings = ksi.E5Embeddings()

    datasets = [load_sample()]
    if args.korquad:
        datasets.append(load_squad_format(args.korquad, "korquad_dev"))
    results: Dict[str, Any] = {
        "opensearch_version": client.info()["version"]["number"],
        "datasets": {d.name: evaluate(d, client, embeddings) for d in datasets},
        "analyzer_samples": analyzer_samples(client),
    }
    if args.squad:
        size = max(len(d.passages) for d in datasets)
        results["english_control"] = baseline_control(load_squad_format(args.squad, "squad_dev", size))
    args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    markdown = to_markdown(results)
    args.output.with_suffix(".md").write_text(markdown, encoding="utf-8")
    print(markdown)


if __name__ == "__main__":
    main()
