"""
Integration tests against a real OpenSearch with the nori plugin.

Skipped unless OPENSEARCH_TEST_URL is set. The Korean Search workflow runs them:

    docker compose --profile korean-search up -d --build --wait opensearch
    OPENSEARCH_TEST_URL=http://localhost:9200 pytest tests/test_opensearch_integration.py
"""
import hashlib
import math
import os

import pytest
from opensearchpy import OpenSearch

from src.korean_search_index import EMBEDDING_DIMENSION, KnowledgeChunk, KoreanSearchIndex

URL = os.getenv("OPENSEARCH_TEST_URL")
pytestmark = pytest.mark.skipif(not URL, reason="OPENSEARCH_TEST_URL is not set")


class CharacterEmbeddings:
    """Offline stand-in for the model: hashed character pairs, normalized"""

    def embed_query(self, text):
        vector = [0.0] * EMBEDDING_DIMENSION
        for pair in zip(text, text[1:]):
            digest = hashlib.sha256("".join(pair).encode("utf-8")).digest()
            vector[int.from_bytes(digest[:4], "big") % EMBEDDING_DIMENSION] += 1.0
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [value / norm for value in vector]

    def embed_documents(self, texts):
        return [self.embed_query(text) for text in texts]


@pytest.fixture
def index():
    client = OpenSearch(hosts=[URL], timeout=60)
    test_index = KoreanSearchIndex(client, CharacterEmbeddings(), alias="test-agri-ko")
    yield test_index
    client.indices.delete(index="test-agri-ko-*")


CHUNKS = [
    KnowledgeChunk("토양의 수분을 일정하게 유지한다.", "soil.pdf", 0, 0),
    KnowledgeChunk("딸기 흰가루병은 습도 변화를 줄여 막는다.", "strawberry.pdf", 0, 0),
    KnowledgeChunk("온실 온도가 높으면 천창을 연다.", "greenhouse.pdf", 0, 0),
]


def test_nori_matches_across_particles_and_compound_nouns(index):
    index.rebuild(CHUNKS)

    # No whitespace-delimited word is shared between the question and the document.
    hits = index.search("토양수분이 낮아요", mode="keyword")

    assert hits[0].source == "soil.pdf"


@pytest.mark.parametrize("mode", ["hybrid", "keyword", "vector"])
def test_every_mode_finds_the_matching_chunk(index, mode):
    index.rebuild(CHUNKS)

    hits = index.search("딸기에 흰가루병이 생겼어요", top_k=2, mode=mode)

    assert hits[0].source == "strawberry.pdf"
    assert len(hits) <= 2


def test_rebuild_swaps_content_and_leaves_one_index(index):
    first = index.rebuild(CHUNKS)
    second = index.rebuild([KnowledgeChunk("파프리카 일소 피해", "paprika.pdf")])

    assert list(index.client.indices.get(index="test-agri-ko-*")) == [second]
    assert first != second
    assert index.count() == 1
    assert index.search("파프리카")[0].source == "paprika.pdf"


def _korean_pdf(text):
    """One-page PDF whose font maps two-byte codes back to Hangul through ToUnicode"""
    codes = "".join(f"{ord(char):04X}" for char in text)
    mappings = "\n".join(f"<{ord(c):04X}> <{ord(c):04X}>" for c in sorted(set(text)))
    cmap = (
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "/CMapName /Test def\n/CMapType 2 def\n"
        "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        f"{len(set(text))} beginbfchar\n{mappings}\nendbfchar\n"
        "endcmap\nend\nend"
    )
    stream = f"BT /F1 12 Tf 40 700 Td <{codes}> Tj ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type0 /BaseFont /Test /Encoding /Identity-H "
        "/DescendantFonts [6 0 R] /ToUnicode 7 0 R >>",
        "<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Test /DW 1000 "
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>",
        f"<< /Length {len(cmap)} >>\nstream\n{cmap}\nendstream",
    ]
    body, offsets = b"%PDF-1.4\n", []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body += f"{number} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    xref = len(body)
    body += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1")
    body += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode("latin-1")
    body += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("latin-1")
    return body


def test_korean_pdf_is_ingested_and_searchable(index, tmp_path):
    from src.ingest_korean_knowledge import ingest

    (tmp_path / "guide.pdf").write_bytes(_korean_pdf("딸기 탄저병은 점적관수로 예방한다."))

    assert ingest(index, tmp_path) == 1

    hit = index.search("탄저병 예방")[0]
    assert (hit.source, hit.content) == ("guide.pdf", "딸기 탄저병은 점적관수로 예방한다.")
