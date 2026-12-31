# 한국어 혼합 검색 (OpenSearch)

> 2026-12-31 추가. 선택 기능이며 기본 검색은 그대로 ChromaDB입니다.
> 로컬과 CI에서 검증한 범위만 적었습니다. 운영 배포나 부하 검증 결과가 아닙니다.

## 왜 추가했나

기존 RAG 검색은 임베딩 모델(`all-MiniLM-L6-v2`)이 영어용이고, 센서 이상이 생겼을 때 보내는 검색어도 영어입니다. 한국어 문서를 넣으면 거의 찾지 못합니다(아래 측정). 한국어 재배 문서도 쓸 수 있도록 한국어 인덱스를 따로 만들었습니다.

## 켜는 방법

```bash
# 1. nori가 들어 있는 OpenSearch 실행
docker compose --profile korean-search up -d --build --wait opensearch

# 2. .env에 RAG_BACKEND=opensearch 추가 후 terra-cortex 다시 만들기
docker compose up -d --build terra-cortex

# 3. data/knowledge_base/ 의 PDF 색인 후 재시작
docker exec terra-cortex python -m src.ingest_korean_knowledge
docker compose restart terra-cortex
```

| 환경변수 | 기본값 | 설명 |
|---|---|---|
| `RAG_BACKEND` | `chroma` | `opensearch`로 바꾸면 한국어 혼합 검색을 씁니다 |
| `OPENSEARCH_URL` | `http://opensearch:9200` | 접속 주소 |
| `OPENSEARCH_USERNAME`, `OPENSEARCH_PASSWORD` | 없음 | 인증을 켠 서버에 붙을 때만 씁니다 |

Compose의 OpenSearch는 인증이 꺼진 개발용이라 `127.0.0.1`에만 포트를 엽니다.

## 인덱스 설계

| 항목 | 선택 | 이유 |
|---|---|---|
| 분석기 | `nori_tokenizer` + 조사·어미 제거 + 한자 읽기 변환 + 소문자화 | 띄어쓰기만으로 나누면 "수분을"과 "수분이"가 다른 단어가 됩니다 |
| 복합어 | `decompound_mode: discard` | "토양수분"을 "토양", "수분"으로 색인해 "토양의 수분"과도 맞춥니다 |
| 본문 `content` | `text` (nori) | BM25 키워드 검색 대상 |
| 출처 `source` | `keyword` | 파일명은 나누지 않고 그대로 저장합니다 |
| `page`, `position` | `integer` | 원문 위치를 되짚고, 같은 입력에 같은 문서 ID를 만듭니다 |
| 벡터 `embedding` | `knn_vector` 384차원, HNSW, 코사인 | `multilingual-e5-small`의 출력 크기입니다. CPU로 돌릴 수 있고 한국어를 지원합니다 |
| 매핑 | `dynamic: strict` | 필드 이름을 잘못 쓰면 조용히 새 필드가 생기는 대신 저장이 실패합니다 |
| 샤드 | 1개, 복제본 0개 | 문서가 많아야 수천 개라 나눌 이유가 없습니다. 복제본은 단일 노드라 둘 수 없습니다 |
| 청크 | 500자, 100자 겹침 | LLM 프롬프트가 청크의 앞 500자만 씁니다. 더 길면 검색에는 걸렸는데 LLM은 못 보는 부분이 생깁니다 |

**점수 합치기.** BM25 점수에는 상한이 없고 코사인 점수에는 있어서 그대로 더할 수 없습니다. 그래서 각 결과를 0~1로 맞춘(min-max) 다음 5:5로 평균합니다. 처음에는 순위만 쓰는 RRF로 만들었는데, 같은 질문으로 재 보니 나은 점이 없어서 바꿨습니다(아래 표). 5:5는 튜닝한 값이 아닙니다. 맞출 실제 질문 데이터가 아직 없습니다. 두 검색에서 후보를 50개씩 뽑아 OpenSearch의 검색 파이프라인 안에서 합칩니다.

**색인 교체.** 다시 색인할 때는 새 인덱스를 완성하고 개수를 확인한 다음 별칭(alias)을 한 번에 옮깁니다. 중간에 실패하면 새 인덱스만 지우고 기존 검색은 계속됩니다. 읽을 수 없는 PDF가 하나라도 있으면 색인을 시작하지 않습니다. 건너뛰면 그 문서의 예전 내용까지 사라지기 때문입니다.

**장애 시 동작.** OpenSearch가 응답하지 않으면 3초 안에 포기하고 RAG 없이 답합니다. 기존 RAG가 꺼졌을 때와 같은 경로입니다.

## 전후 비교

2026-12-31에 GitHub Actions에서 실제로 돌린 값입니다([실행 기록](https://github.com/joeylife94/terraneuron-smartfarm-platform/actions/runs/52896791774), OpenSearch 2.19.9). 추정한 숫자는 없습니다.

**방법.** 두 방식에 같은 문서와 같은 질문을 넣고, 정답 문서가 상위 몇 번째에 나오는지 봤습니다. 문서 하나를 청크 하나로 넣어 청크 크기 차이가 섞이지 않게 했습니다. 기존 방식은 서비스가 쓰는 `KnowledgeBaseIngester`와 `RAGAdvisor`를 그대로 호출했습니다. Recall@3은 정답이 3위 안에 든 비율이고, 서비스가 LLM에 넘기는 개수가 3개입니다.

**KorQuAD 1.0 dev** (한국어 위키백과, 문단 961개, 질문 5,774개)

| 방식 | Recall@1 | Recall@3 | MRR@10 |
|---|---:|---:|---:|
| 기존: Chroma + all-MiniLM-L6-v2 | 0.021 | 0.035 | 0.032 |
| 키워드만 (기본 분석기) | 0.761 | 0.860 | 0.815 |
| 키워드만 (nori) | 0.903 | 0.976 | 0.940 |
| 벡터만 (multilingual-e5-small) | 0.776 | 0.910 | 0.848 |
| 혼합 (RRF) | 0.852 | 0.961 | 0.909 |
| **신규: 혼합 (nori + e5, 점수 정규화 5:5)** | **0.900** | **0.976** | **0.939** |

**스마트팜 샘플** (새로 쓴 예시 문서 40개, 질문 40개)

| 방식 | Recall@1 | Recall@3 | 같은 용어로 물음, Recall@3 (20문항) | 다른 말로 물음, Recall@3 (20문항) |
|---|---:|---:|---:|---:|
| 기존: Chroma + all-MiniLM-L6-v2 | 0.075 | 0.250 | 0.350 | 0.150 |
| 키워드만 (기본 분석기) | 0.350 | 0.600 | 0.550 | 0.650 |
| 키워드만 (nori) | 0.650 | 0.775 | 1.000 | 0.550 |
| 벡터만 (multilingual-e5-small) | 0.775 | 0.950 | 1.000 | 0.900 |
| 혼합 (RRF) | 0.775 | 0.925 | 1.000 | 0.850 |
| **신규: 혼합 (nori + e5, 점수 정규화 5:5)** | **0.775** | **0.925** | **1.000** | **0.850** |

읽는 법:

- **기존 방식은 한국어에서 거의 동작하지 않습니다.** 설정이 잘못된 것인지 보려고 같은 코드에 영어 문서(SQuAD 1.1, 문단 989개, 질문 5,401개)를 넣었더니 Recall@3이 0.797이었습니다. 영어에서는 되고 한국어에서 안 됩니다.
- **nori의 효과:** 같은 BM25라도 분석기만 바꾸면 KorQuAD Recall@3이 0.860에서 0.976이 됩니다.
- **벡터의 효과:** 다른 말로 물었을 때 nori만 쓰면 0.550, 벡터를 합치면 0.850입니다.
- 기존 방식의 값은 실행마다 조금 달라집니다. 앞선 실행에서는 KorQuAD Recall@3이 0.032였습니다. 나머지 방식은 두 실행의 값이 같았습니다.

데이터: [KorQuAD 1.0](https://korquad.github.io/category/1.0_ENG.html)(CC BY-ND 2.0 KR)과 SQuAD 1.1(CC BY-SA 4.0)은 실행할 때만 내려받고 저장소에 넣지 않았습니다. 샘플은 `services/terra-cortex/eval/smartfarm_sample_ko.json`에 있습니다.

다시 실행하려면:

```bash
cd services/terra-cortex
OPENSEARCH_URL=http://localhost:9200 python -m eval.compare_korean_search --korquad /path/to/KorQuAD_v1.0_dev.json --squad /path/to/dev-v1.1.json
```

검색 관련 파일이 바뀐 PR마다 `Korean Search` 워크플로가 같은 비교를 돌리고 결과를 실행 요약에 남깁니다.

## 한계

- **샘플 질문은 40개이고 이 평가를 위해 새로 쓴 것입니다.** 실제 농가 질문이 아니라서 방향을 보는 용도입니다. 한 문항이 2.5%p입니다.
- **KorQuAD는 위키백과 문서입니다.** 문단을 보고 만든 질문이라 같은 단어가 많이 겹쳐 키워드 검색에 유리합니다. 정답 문단이 하나뿐이라 다른 문단에 답이 있어도 틀린 것으로 셉니다.
- **점수 합치는 방식은 이 질문들을 보고 골랐습니다.** 새 질문에서도 같은 차이가 난다고 말할 수 없습니다.
- **혼합이 항상 1등은 아닙니다.** 샘플에서는 벡터만 쓴 쪽이 한 문항 더 맞혔고, KorQuAD에서는 nori 키워드만 쓴 쪽과 거의 같습니다. 질문 유형이 바뀌어도 크게 무너지지 않는 쪽이라 골랐습니다.
- **실제 한국어 재배 PDF로는 확인하지 않았습니다.** 테스트에서 만든 한 줄짜리 PDF만 색인부터 검색까지 확인했습니다. 청크 크기의 효과와 LLM 답변 품질도 재지 않았습니다.
- **운영 경험이 아닙니다.** 단일 노드, 인증 꺼짐, 부하 테스트 없음입니다.
- `KnowledgeCollector`가 자동으로 쌓는 지식은 아직 ChromaDB에만 들어갑니다.
- 농업 용어 사전을 넣지 않아 "잿빛곰팡이병"이 "잿 / 빛 / 곰팡이 / 병"으로 나뉩니다. 샘플에서는 그래도 찾았습니다.

## 코드 위치

- `services/terra-cortex/src/korean_search_index.py`: 매핑, 검색 파이프라인, 색인 교체, 검색
- `services/terra-cortex/src/ingest_korean_knowledge.py`: PDF 색인 명령
- `services/terra-cortex/src/opensearch_advisor.py`: `RAGAdvisor`와 같은 메서드를 가진 OpenSearch 구현
- `services/terra-cortex/eval/`: 비교 스크립트와 샘플 데이터
