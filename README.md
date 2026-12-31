# nentai

hitomi.la를 개인용으로 보는 웹 뷰어. [Pupil](https://codeberg.org/pupil/Pupil) 안드로이드 앱의
hitomi 클라이언트와 검색 모델을 Python으로 옮기고, 웹 UI를 새로 만들었다. 출처와 라이선스는 `NOTICE` 참고.

## 기능

- 검색: `female:glasses artist:abc -male:yaoi a|b` 형식, 태그 자동완성, 정렬(최신·발행일·인기 일/주/월/년·랜덤)
- 기본 필터: 언어(여러 개면 OR)와 차단 태그를 모든 검색·와치에 적용. 검색 화면에서 끌 수 있음
- 작품 상세: 메타데이터 태그 칩(검색·추가·제외·즐겨찾기 태그·와치·차단), 페이지 썸네일, 관련 작품
- 리더: 세로 스크롤 / 한 장씩 / 두 장씩, 좌→우·우→좌, 너비·높이·원본 맞춤, 키보드·탭·스와이프, 미리 불러오기
- 즐겨찾기(작품·태그), 읽은 기록과 이어 읽기, 검색 기록
- 와치리스트: 검색어를 등록하면 주기적으로(기본 6시간) 새 작품을 확인. 첫 확인 때는 현재 목록만 기억함
- 번역(일본어 작품): 상세 화면에서 요청하면 백그라운드에서 대사를 인식(OCR)하고 NVIDIA NIM의 LLM으로
  한국어 번역. 리더에서 말풍선 위에 덮거나 자막으로 표시. 이미지는 바꾸지 않음. 미성년자 관련 태그가
  있는 작품은 번역하지 않음

## 구조

```
nentai/hitomi/   hitomi 클라이언트 (gg.js, 이미지 URL, nozomi, 제목 b-tree, 자동완성)
nentai/query.py  검색어 파싱과 AND/OR/NOT 평가 (numpy id 배열)
nentai/service.py 캐시(작품 정보·검색 결과·이미지 디스크 캐시)와 업스트림 동시성 제한
nentai/store.py  SQLite: 설정, 즐겨찾기, 기록, 와치, 작품 정보 캐시, 번역 결과
nentai/translate.py 번역 작업 큐: OCR 사이드카 호출, 페이지 묶음 단위 LLM 번역, 재시작 후 이어서 진행
ocr/             OCR 사이드카(별도 이미지): comic-text-detector(ONNX)로 글상자 검출, manga-ocr로 인식
nentai/app.py    FastAPI API + 정적 파일, oauth2-proxy 세션 재확인
static/          프레임워크 없는 SPA (hash 라우팅)
```

이미지는 서버가 hitomi에 `Referer: https://hitomi.la/reader/<id>.html`로 받아서 넘겨준다(브라우저가 직접
받으면 403). 프록시는 작품 ID와 페이지 번호만 받고 URL을 직접 받지 않는다. 받은 이미지는
`data/cache`에 저장하고, `NENTAI_CACHE_MAX_GB`(기본 5)를 넘으면 오래 안 쓴 것부터 지운다.

## 개발

```bash
python3 -m venv /tmp/nentai-venv && /tmp/nentai-venv/bin/pip install -r requirements.lock pytest pytest-asyncio
NENTAI_DATA=/tmp/nentai-data /tmp/nentai-venv/bin/python -m nentai.app   # http://127.0.0.1:8780
PYTHONDONTWRITEBYTECODE=1 /tmp/nentai-venv/bin/python -m pytest -q -p no:cacheprovider
```

## 환경 변수

| 이름 | 기본값 | 설명 |
| --- | --- | --- |
| `NENTAI_DATA` | `data` | SQLite와 이미지 캐시 위치 |
| `NENTAI_HOST` / `NENTAI_PORT` | `127.0.0.1` / `8780` | 수신 주소 |
| `NENTAI_CACHE_MAX_GB` | `5` | 이미지 캐시 상한 |
| `NENTAI_AUTH_CHECK_URL` | 없음 | oauth2-proxy `/oauth2/auth`. 설정하면 모든 요청에서 세션 확인 |
| `NENTAI_PUBLIC_HOST` | 없음 | 세션 확인 때 보낼 외부 호스트 이름 |
| `NENTAI_ALLOWED_EMAILS_FILE` | 없음 | 허용 이메일 목록 파일(한 줄에 하나) |
| `NENTAI_UPSTREAM_CONCURRENCY` | `8` | hitomi 이미지 동시 요청 수 |
| `NENTAI_BACKGROUND` | `1` | 와치 확인·캐시 정리·번역 백그라운드 작업 |
| `NENTAI_OCR_URL` | 없음 | OCR 사이드카 주소. 이것과 키 파일이 있어야 번역 기능이 켜짐 |
| `NENTAI_NIM_KEY_FILE` | 없음 | 번역 API 키 파일(요청마다 읽음, Bearer로 전송) |
| `NENTAI_NIM_MODEL` | `google/gemma-4-31b-it` | 번역 모델 |
| `NENTAI_NIM_URL` | NIM chat completions | OpenAI 호환 엔드포인트(BAZE: `https://api.baze.co/v1/gateway/chat/completions/`, 모델 `google/gemma-4-31B-it`) |
| `NENTAI_TRANSLATE_CHUNK_PAGES` | `10` | 한 번 요청에 묶는 페이지 수(말풍선 80개를 넘으면 더 나눔) |
| `NENTAI_NIM_TIMEOUT` / `NENTAI_NIM_ATTEMPTS` | `600` / `3` | 요청 제한 시간(초)과 시도 횟수 |
| `NENTAI_NIM_STREAM` | `1` | 스트리밍(SSE)으로 받기. 게이트웨이 시간 제한에 덜 걸림. `0`이면 한 번에 받음 |

## OCR 사이드카 개발

```bash
python3 -m venv /tmp/ocr-venv
/tmp/ocr-venv/bin/pip install --no-deps --index-url https://download.pytorch.org/whl/cpu torch==2.15.0
/tmp/ocr-venv/bin/pip install -r ocr/requirements.lock
/tmp/ocr-venv/bin/python ocr/fetch_models.py /tmp/ocr-models
OCR_MODELS=/tmp/ocr-models OCR_PORT=8791 /tmp/ocr-venv/bin/python ocr/server.py
curl --data-binary @page.webp http://127.0.0.1:8791/ocr
```

## 배포

운영 Compose는 `/home/ubuntu/docker/stacks/nentai/compose.yaml`. `deploy/`의 파일은 다음 변경의
초안이며, 운영 반영은 승인 후 `/home/ubuntu/docker/AGENTS.md`의 변경 절차에 따라 진행한다.
