# 💰 용돈기입장 CLI (`budget_app`) — 코디세이 2-1 과제

> **"예외 상황에서도 데이터가 안전한 작은 서비스"**
> Python 3.10+ **표준 라이브러리만**으로 만든 가계부 CLI.
> JSONL 3종(+보너스) 영구 저장 · 제너레이터 스트리밍 · 데코레이터 · 원자적 저장(`.tmp` → `os.replace`) · 97개 단위/통합 테스트.

- 외부 패키지 **0개** (`pip install` 불필요) — `argparse`, `json`, `csv`, `zipfile`, `heapq`, `dataclasses`, `unicodedata`, `logging`, `unittest` 등 표준 라이브러리만 사용
- 실행: `python -m budget_app <command> [options]` (Python 3.10 이상, 개발·검증 환경 3.12)
- 저장: 기본 `./data` 폴더의 **JSONL 3종 + 보너스 2종** (`transactions.jsonl`, `categories.jsonl`, `budgets.jsonl`, `recurring.jsonl`, `meta.json`), 모든 명령에서 `-data-dir` / `--data-dir` 로 변경 가능
- 테스트: `python -m unittest discover -s tests -v` → **97 tests OK**

---

## 1. 구현 현황 (필수 10개 + 보너스 4종)

| # | 기능 | 명령 | 상태 | 핵심 구현 |
|---|------|------|:---:|---|
| 1 | 내역 추가 | `add` (대화형 `input()`) | ✅ | `cli.cmd_add` → `service.add_transaction`, 등록된 카테고리 확인, 기본 카테고리 자동 생성 |
| 2 | 목록 | `list [-limit N]` (기본 20) | ✅ | `service.list_transactions` — 제너레이터 + `heapq.nlargest`, 최신순 |
| 3 | 검색 | `search -from -to -category -type -q -tag` | ✅ | `service.search_transactions` — 제너레이터 필터 파이프라인, 최신순 |
| 4 | 요약 | `summary -month YYYY-MM -top N` | ✅ | `service.summary` — 총수입·총지출·잔액 + 예산 사용률(%)·초과 경고 + 지출 TOP N, 데이터 없는 달 `데이터 없음` |
| 5 | 예산 | `budget set / show / list` | ✅ | `service.set_budget` / `get_budget` / `list_budgets`, `budgets.jsonl` 영구 저장(월당 1건) |
| 6 | 카테고리 | `category add / list / remove [-replace]` | ✅ | 사용 중이면 삭제 차단(`CategoryInUseError`), `-replace` 로 일괄 대체 후 삭제 |
| 7 | 수정 | `update -id ... [-date -type -category -amount -memo -tags]` | ✅ | **옵션 고정 방식**(대화형 없음), 원자적 파일 교체 |
| 8 | 삭제 | `delete -id <id>` | ✅ | 없는 ID 오류 처리, 원자적 파일 교체 |
| 9 | CSV 입출력 | `export` / `import` | ✅ | 고정 스키마 `date,type,category,amount,memo,tags`(UTF-8, 헤더 포함), `export` 는 `-month` 또는 `-from`+`-to` 필수 |
| 10 | 오류 처리 | 전 명령 공통 | ✅ | `[오류] 원인` + `[힌트] 해결 방법`, Traceback 금지, 오류 시 종료 코드 ≠ 0 |
| B1 | 백업 | `backup [-out DIR]` | ✅ | 타임스탬프 ZIP(`budget_backup_YYYYMMDD-HHMMSS.zip`) + `manifest.json`(SHA-256) |
| B2 | 반복 내역 | `recurring add / list / apply` | ✅ | `recurring.jsonl`, 특정 월 생성, 중복 적용 방지(`applied_months`), 말일 자동 보정 |
| B3 | 정렬된 콘솔 테이블 | 전 목록 출력 | ✅ | `formatter.render_table` — East Asian Width 기반 한글 폭 정렬 박스 테이블 |
| B4 | 원자적 저장 | 모든 쓰기 | ✅ | `.tmp` 작성 → `flush`/`fsync` → `os.replace`, 실패 시 원본 보존 + `.tmp` 정리 |

---

## 2. 빠른 시작

```bash
# 0) 준비: Python 3.10+ 만 있으면 됩니다. 설치할 패키지는 없습니다.
python3 --version

# 1) 프로젝트 루트(이 README 가 있는 폴더)에서 실행
python3 -m budget_app -help

# 2) 대화형 입력으로 첫 내역 등록 (날짜·유형·카테고리·금액·메모·태그 순)
python3 -m budget_app add

# 3) 목록·검색·요약
python3 -m budget_app list -limit 10
python3 -m budget_app search -from 2026-12-01 -to 2026-12-31 -category food -q 김치
python3 -m budget_app budget set -month 2026-12 -amount 500000
python3 -m budget_app summary -month 2026-12 -top 3

# 4) 다른 폴더를 데이터 저장소로 쓰고 싶을 때 (어느 위치든 -data-dir / --data-dir)
python3 -m budget_app list -data-dir ./my_data
python3 -m budget_app --data-dir ./my_data summary -month 2026-12

# 5) 테스트 (97개)
python3 -m unittest discover -s tests -v
```

> **옵션 표기 호환**: 문제기술의 단일 대시(`-limit`, `-from`, `-to`, `-month`, `-help`, `-id`, `-out`, `-top`, `-amount`, `-category`, `-type`, `-q`, `-tag`, `-data-dir`, `-replace`, `-day`, `-memo`, `-tags`, `-file`)와 이중 대시(`--limit`, `--from`, ...)를 **모두 같은 의미로** 받습니다. `argparse(allow_abbrev=False)` 로 접두사 오인을 막았습니다.

### 대화형 `add` 입력 순서

```
$ python3 -m budget_app add
=== 새 내역 등록 (대화형 입력 · Ctrl+C 로 취소) ===
날짜 (YYYY-MM-DD) [Enter=2026-12-19]: 2026-12-01
유형 (income/expense) [Enter=expense]: expense
등록된 카테고리: food, transport, rent, salary, etc
카테고리: food
금액 (원): 12000
메모 (선택): 점심 김치찌개
태그 (선택, 쉼표로 구분): 점심,외식
[저장 완료] id=TX-000001
  TX-000001 | 2026-12-01 | 지출 | food | 12,000원 | 점심 김치찌개 | #점심 #외식
```

- 잘못된 값은 `[오류]`/`[힌트]` 를 보여주고 **그 항목만 다시 묻습니다**. 날짜·유형·메모·태그는 `Enter` 로 기본값/빈 값 허용.
- 입력이 중간에 끊기면(EOF) 저장하지 않고 `[오류] 입력이 끝나 등록을 취소했습니다.` + 종료 코드 `130`.
- 성공 시 첫 줄은 항상 `[저장 완료] id=TX-000001` 형식(ID는 6자리 0 채움).

---

## 3. 프로젝트 구조

```
2-1-budget-app/
├── README.md
├── .gitignore                    # data/, backups/, *.tmp, __pycache__ 등 커밋 제외
├── budget_app/
│   ├── __init__.py               # 패키지 공개 API (main, BudgetService, 모델, 예외)
│   ├── __main__.py               # python -m budget_app 진입점
│   ├── errors.py                 # 도메인 예외 계층 (message + hint + exit_code)
│   ├── models.py                 # dataclass + 타입 힌트 (Transaction, Category, Budget, RecurringRule, Summary)
│   ├── decorators.py             # @handle_errors, @log_execution, @measure_time
│   ├── storage.py                # JSONL 저장소: iter_jsonl(yield), atomic_write_text(.tmp→os.replace)
│   ├── service.py                # BudgetService — 검증·비즈니스 로직·CSV·백업·반복
│   ├── formatter.py              # 폭 정렬 테이블·요약·막대 게이지 (외부 라이브러리 0)
│   └── cli.py                    # argparse 파서 + 명령 핸들러 + main()
└── tests/
    └── test_budget_app.py        # unittest 97개 (단위 + in-process CLI + 실제 서브프로세스)
```

실행 중 생성되는 것(모두 `.gitignore` 로 커밋 제외):

```
data/
├── transactions.jsonl   # 내역 (1줄 = 1건)
├── categories.jsonl     # 카테고리
├── budgets.jsonl        # 월 예산 (월당 1줄)
├── recurring.jsonl      # 반복 내역 규칙 (보너스)
├── meta.json            # ID 시퀀스 (TX/RC 번호 재사용 방지)
├── backups/             # backup 명령 ZIP (budget_backup_YYYYMMDD-HHMMSS.zip)
└── logs/app.log         # @log_execution / @measure_time 실행 로그
```

---

## 4. 4계층 아키텍처

```
┌───────────────────────────────────────────────────────────────────────┐
│  cli.py            (표현 계층)                                          │
│  argparse 파서 · 대화형 _prompt · cmd_* 핸들러 · @handle_errors         │
│  출력은 formatter.py(= 표시 전용)에 위임, 파일 형식은 전혀 모른다           │
└───────────────────────────────┬───────────────────────────────────────┘
                                │  명령 → 서비스 메서드 호출 (문자열 인자)
┌───────────────────────────────▼───────────────────────────────────────┐
│  service.py        (비즈니스 로직 계층)  class BudgetService            │
│  입력 검증(parse_*/normalize_*) · 검색 필터 · 요약/예산 사용률 ·          │
│  카테고리 규칙 · CSV 입출력 · 백업 · 반복 내역                             │
│  @measure_time + @log_execution 로 모든 공개 메서드 계측                  │
└───────────────────────────────┬───────────────────────────────────────┘
                                │  도메인 객체(Transaction 등) 단위
┌───────────────────────────────▼───────────────────────────────────────┐
│  storage.py        (저장소 계층)                                        │
│  TransactionRepository · CategoryStore · BudgetStore · RecurringStore ·│
│  MetaStore · iter_jsonl(yield) · atomic_write_text(.tmp → os.replace)  │
└───────────────────────────────┬───────────────────────────────────────┘
                                │  dict ↔ dataclass 변환
┌───────────────────────────────▼───────────────────────────────────────┐
│  models.py         (도메인 모델)  dataclass(slots=True) + 타입 힌트       │
│  Transaction · Category · Budget · RecurringRule · Summary             │
└───────────────────────────────────────────────────────────────────────┘
   가로 관심사: decorators.py (오류/로그/시간) · errors.py (예외) · formatter.py (표시)
```

### 계층별 책임

| 계층 | 파일 | 핵심 클래스·함수 | 책임 | 이 계층이 **하지 않는** 것 |
|------|------|------------------|------|---------------------------|
| 모델 | `models.py` | `Transaction`, `Category`, `Budget`, `RecurringRule`, `Summary` | 필드 계약, `to_dict()`/`from_dict()`, 파생 값(`type_label`, `usage_percent`, `is_over_budget`) | 파일 I/O, 검증 메시지 |
| 저장소 | `storage.py` | `iter_jsonl`, `atomic_write_text`, `TransactionRepository`, `CategoryStore`, `BudgetStore`, `RecurringStore`, `MetaStore` | JSONL 한 줄 ↔ 객체, 제너레이터 스트리밍, 원자적 교체, 손상 줄 건너뛰기, ID 시퀀스 | 비즈니스 규칙(예: 카테고리 사용 여부) |
| 서비스 | `service.py` | `BudgetService` (+ 결과 dataclass `ExportResult` 등) | 입력 검증·정규화, 등록 카테고리 확인, 최신순 정렬/검색, 요약·예산 사용률, CSV·백업·반복, 원자적 일괄 변경 | 콘솔 출력 문자열, argparse |
| 표현(CLI) | `cli.py` | `BudgetArgumentParser`, `build_parser`, `_prompt`, `cmd_*`, `main` | 인자 파싱(단일/이중 대시), 대화형 입력, `@handle_errors` 로 종료 코드 변환, `formatter` 호출 | 파일 경로·JSON 스키마 |
| 표시 | `formatter.py` | `display_width`, `pad`, `render_table`, `render_summary`, `render_transactions`, `render_bar` | 한글 전각 폭 계산·정렬 테이블, 금액 표기, 요약/막대 | 데이터 변경 |
| 횡단 | `decorators.py`, `errors.py` | `handle_errors`, `log_execution`, `measure_time`, `BudgetAppError` 계열 | 공통 예외→메시지/코드 변환, 실행 로그, 소요 시간 | 도메인 로직 |

**의존 방향은 항상 아래(표현 → 서비스 → 저장소 → 모델) 단방향**이며, `storage.py` 는 `service.py` 를, `models.py` 는 아무 계층도 import 하지 않습니다. 그래서 저장소 단위 테스트(`StorageTests`)는 서비스 없이 그대로 돌고, 서비스 테스트는 CLI 없이 돌며, CLI 는 `main([...])` 를 직접 호출해 검증합니다.

---

## 5. 저장 파일 위치와 형식 (JSONL)

- 기본 폴더: **`./data`** (현재 작업 디렉터리 기준). 모든 명령에서 `-data-dir DIR` / `--data-dir DIR` 로 변경(명령 앞·뒤 모두 가능).
- 형식: **UTF-8 JSON Lines** — 한 줄에 JSON 객체 하나, `ensure_ascii=False`(한글 그대로), `\n` 종료. 레코드 안에 개행이 없어 줄 단위 스트리밍이 안전합니다.
- 파일이 없으면 빈 목록으로 취급하며, 첫 쓰기/최초 실행 시 생성됩니다.

### 5.1 `transactions.jsonl`

```json
{"id": "TX-000001", "date": "2026-12-01", "type": "expense", "category": "food", "amount": 12000, "memo": "점심 김치찌개", "tags": ["점심", "외식"], "created_at": "2026-12-19T19:42:52"}
```

| 키 | 타입 | 설명 |
|----|------|------|
| `id` | string | `TX-` + 6자리 숫자. `meta.json` 시퀀스로 발급, 삭제해도 번호를 재사용하지 않음 |
| `date` | string | `YYYY-MM-DD` (정규화 저장) |
| `type` | string | `"income"` \| `"expense"` |
| `category` | string | 등록된 카테고리 이름(소문자 정규화) |
| `amount` | int | 1 ≤ 금액 ≤ 1,000,000,000,000 (정수) |
| `memo` | string | 공백 정리, 최대 200자 |
| `tags` | string[] | 중복 제거, 각 20자 이하, 최대 10개 |
| `created_at` | string | ISO-8601 등록 시각 |

### 5.2 `categories.jsonl` — 기본 카테고리 자동 생성 **안 A**

```json
{"name": "food", "created_at": "2026-12-19T19:42:52"}
```

- **채택한 안 A**: `categories.jsonl` 파일이 **없을 때(최초 실행)** 기본 카테고리 `food, transport, rent, salary, etc` 5개를 자동 생성합니다. (`CategoryStore.ensure_defaults` → `BudgetService.__init__` 에서 호출)
- 이미 파일이 있으면(사용자가 기본 카테고리를 지우거나 이름을 바꾼 뒤 포함) **다시 만들지 않습니다**. 즉 기본 카테고리도 다른 카테고리와 똑같이 삭제·추가할 수 있습니다.
- 이름 규칙: 한글·영문 소문자·숫자·`_`·`-`, 1~20자 (`^[0-9a-z가-힣_-]{1,20}$`), 소문자로 정규화.

### 5.3 `budgets.jsonl` — 월 예산(월당 1줄)

```json
{"month": "2026-12", "amount": 500000, "updated_at": "2026-12-19T19:42:53"}
```

### 5.4 `recurring.jsonl` (보너스)

```json
{"id": "RC-000001", "type": "expense", "category": "rent", "amount": 500000, "day": 25, "memo": "월세", "tags": ["고정"], "active": true, "applied_months": ["2026-12"], "created_at": "2026-12-19T19:42:53"}
```

- `day`: 매월 생성일(1~31). 그 달의 말일보다 크면 말일로 보정(2월 31일 → 2월 28/29일).
- `applied_months`: 이미 내역을 만든 달 목록 — 같은 달에 두 번 `apply` 해도 중복 생성되지 않습니다.

### 5.5 `meta.json`, `logs/app.log`, `backups/`

- `meta.json`: `{"last_transaction_seq": 12, "last_recurring_seq": 2}` — ID 시퀀스. 파일이 없거나 깨져도 저장된 내역의 최대 번호를 기준으로 이어서 발급.
- `logs/app.log`: 명령 실행 한 줄, 각 서비스 호출(`→/←`), 실행 시간(`⏱`, DEBUG), 손상 줄 경고. 콘솔 출력은 어지럽히지 않도록 **파일에만** 기록.
- `backups/budget_backup_YYYYMMDD-HHMMSS.zip`: `backup` 명령 결과.

> 손상 내성: 읽는 중 JSON 파싱에 실패한 줄(또는 필수 키가 없는 줄)은 경고 로그를 남기고 **건너뛴 뒤** 나머지 정상 레코드로 계속 동작합니다. 쓰기는 항상 `.tmp` → `os.replace` 이므로 쓰다가 프로그램이 죽어도 기존 파일이 반쪽으로 남지 않습니다.

---

## 6. 주요 명령어와 예시

### 6.1 명령 요약

| 명령 | 옵션 | 설명 |
|------|------|------|
| `add` | — (대화형) | 날짜·유형·카테고리·금액·메모·태그 순으로 입력받아 등록 |
| `list` | `-limit/--limit N` (기본 20) | 최신순 목록. `-limit 0` 등은 오류 |
| `search` | `-from/--from`, `-to/--to`, `-category/--category`, `-type/--type`, `-q/--q`, `-tag/--tag`, `-limit/--limit` | 조건 조합 검색(최신순). `-q` 는 ID·카테고리·메모·태그 부분 일치(대소문자 무시), `-tag` 는 태그 완전 일치(`#` 유무 무관) |
| `summary` | `-month/--month YYYY-MM`(기본 이번 달), `-top/--top N`(기본 3) | 총수입·총지출·잔액 + 예산 사용률·초과 경고 + 지출 TOP N 카테고리. 내역 없는 달은 `데이터 없음` |
| `budget set` | `-month`, `-amount` (둘 다 필수) | 월 예산 설정(같은 달이면 덮어쓰기) |
| `budget show` | `-month` (필수) | 월 예산 조회(없으면 오류) |
| `budget list` | — | 설정된 모든 월 예산 |
| `category add` | `NAME` (위치 인자) | 카테고리 추가 |
| `category list` | — | 카테고리 목록과 사용 건수 |
| `category remove` | `NAME`, `-replace/--replace NAME` | 삭제. 사용 중이고 대체가 없으면 오류, `-replace` 로 대체 후 삭제 |
| `update` | `-id` (필수) + 바꿀 필드만 `-date -type -category -amount -memo -tags` | 지정한 필드만 수정 (**대화형 입력 없음**) |
| `delete` | `-id` (필수) | 내역 삭제 |
| `export` | `-month` 또는 `-from`+`-to` (필수), `-out FILE.csv` | CSV 내보내기(날짜 오름차순) |
| `import` | `FILE.csv` (위치 인자) 또는 `-file/--file`/`-in/--in` | CSV 가져오기 |
| `backup` | `-out/--out DIR` | 타임스탬프 ZIP 백업 |
| `recurring add` | `-type -category -amount`(필수), `-day`(기본 1), `-memo`, `-tags` | 반복 규칙 등록 |
| `recurring list` | — | 반복 규칙 목록 |
| `recurring apply` | `-month` (필수) | 그 달의 반복 내역 생성(이미 적용된 규칙은 건너뜀) |
| 공통 | `-data-dir/--data-dir DIR`, `-help/--help/-h` | 데이터 폴더, 도움말 (하위 명령에서도 `-help` 가능) |

### 6.2 실행 예시

```bash
$ python3 -m budget_app list -limit 2
총 4건 중 최신 2건 (최신순)
┌───────────┬────────────┬──────┬──────────┬─────────────┬────────────────────┬─────────────┐
│ ID        │ 날짜       │ 유형 │ 카테고리 │        금액 │ 메모               │ 태그        │
├───────────┼────────────┼──────┼──────────┼─────────────┼────────────────────┼─────────────┤
│ TX-000004 │ 2026-12-05 │ 수입 │ salary   │ 3,000,000원 │ 월급               │ -           │
│ TX-000002 │ 2026-12-05 │ 수입 │ salary   │ 3,000,000원 │ 월급               │ -           │
└───────────┴────────────┴──────┴──────────┴─────────────┴────────────────────┴─────────────┘

$ python3 -m budget_app search -from 2026-12-01 -to 2026-12-31 -type expense -q 김치
검색 결과 1건 (최신순)
┌───────────┬────────────┬──────┬──────────┬──────────┬────────────────────┬─────────────┐
│ ID        │ 날짜       │ 유형 │ 카테고리 │     금액 │ 메모               │ 태그        │
├───────────┼────────────┼──────┼──────────┼──────────┼────────────────────┼─────────────┤
│ TX-000001 │ 2026-12-01 │ 지출 │ food     │ 15,000원 │ 점심 김치찌개+음료 │ #점심 #외식 │
└───────────┴────────────┴──────┴──────────┴──────────┴────────────────────┴─────────────┘

$ python3 -m budget_app budget set -month 2026-12 -amount 10000
[예산 저장 완료] 2026-12 예산 10,000원

$ python3 -m budget_app summary -month 2026-12 -top 3
══ 2026-12 요약 (총 2건) ══
  총수입  : 3,000,000원
  총지출  : 15,000원
  잔액    : 2,985,000원
  예산    : 10,000원
  사용률  :  150.0% [██████████]
  [경고] 예산 초과! 5,000원 초과했습니다. (예산 10,000원 / 지출 15,000원)
  지출 TOP 1
    1. food                 15,000원 (1건, 100.0%)

$ python3 -m budget_app summary -month 2026-11
[2026-11 요약] 데이터 없음
```

```bash
$ python3 -m budget_app update -id TX-000001 -amount 15000 -memo "점심 김치찌개+음료"
[수정 완료] id=TX-000001
  TX-000001 | 2026-12-01 | 지출 | food | 15,000원 | 점심 김치찌개+음료 | #점심 #외식

$ python3 -m budget_app delete -id TX-000002
[삭제 완료] id=TX-000002
  TX-000002 | 2026-12-05 | 수입 | salary | 3,000,000원 | 월급 | -

$ python3 -m budget_app category add cafe
[카테고리 추가 완료] cafe

$ python3 -m budget_app category remove food
[오류] 'food' 카테고리는 내역 2건, 반복 규칙 0건에서 사용 중이라 삭제할 수 없습니다 (예: TX-000001, TX-000003).
[힌트] `category remove food -replace <대체 카테고리>` 로 사용 중인 내역을 옮긴 뒤 삭제하세요.

$ python3 -m budget_app category remove food -replace etc
[카테고리 삭제 완료] food — 내역 2건, 반복 규칙 0건을 'etc'(으)로 대체한 뒤 삭제

$ python3 -m budget_app category list
총 5개 카테고리
┌──────┬───────────┬──────┬─────────────────────┐
│ 번호 │ 카테고리  │ 사용 │ 등록 시각           │
├──────┼───────────┼──────┼─────────────────────┤
│    1 │ transport │  0건 │ 2026-12-19T19:42:52 │
│    2 │ rent      │  0건 │ 2026-12-19T19:42:52 │
│    3 │ salary    │  0건 │ 2026-12-19T19:42:52 │
│    4 │ etc       │  2건 │ 2026-12-19T19:42:52 │
│    5 │ cafe      │  0건 │ 2026-12-19T19:42:52 │
└──────┴───────────┴──────┴─────────────────────┘
```

```bash
$ python3 -m budget_app export -month 2026-12 -out dec.csv
[내보내기 완료] 2건 → /path/to/dec.csv
$ cat dec.csv
date,type,category,amount,memo,tags
2026-12-01,expense,food,15000,점심 김치찌개+음료,점심;외식
2026-12-05,income,salary,3000000,월급,

$ python3 -m budget_app import dec.csv
[가져오기 완료] 2건 등록 (건너뜀 0건)

$ python3 -m budget_app backup
[백업 완료] /path/to/data/backups/budget_backup_20261219-194253.zip (1,282 bytes)

$ python3 -m budget_app recurring add -type expense -category rent -amount 500000 -day 25 -memo 월세
[반복내역 등록 완료] id=RC-000001 — 매월 25일 · 지출 · rent · 500,000원
$ python3 -m budget_app recurring apply -month 2026-12
[반복내역 적용] 2026-12: 1건 생성, 0건 건너뜀
  생성된 ID: TX-000005
$ python3 -m budget_app recurring apply -month 2026-12
[반복내역 적용] 2026-12: 새로 생성된 내역이 없습니다. (이미 적용된 규칙 또는 비활성 규칙 1건)
```

### 6.3 오류 예시

```bash
$ python3 -m budget_app delete -id TX-999999
[오류] 해당 ID의 내역을 찾을 수 없습니다: TX-999999
[힌트] `list` 명령으로 등록된 ID를 확인하세요.           # 종료 코드 1

$ python3 -m budget_app export
[오류] 내보내기 범위를 지정해야 합니다. (-month 또는 -from 과 -to)
[힌트] 예) export -month 2026-12 -out dec.csv  /  export -from 2026-12-01 -to 2026-12-31 -out dec.csv   # 종료 코드 1

$ python3 -m budget_app list -limit abc
[오류] argument -limit/--limit: invalid int value: 'abc'
[힌트] `python -m budget_app -help` 로 전체 도움말을 확인하세요.          # 종료 코드 2

$ python3 -m budget_app bogus
[오류] argument <command>: invalid choice: 'bogus' (choose from add, list, search, summary, budget, category, update, delete, export, import, backup, recurring)
[힌트] `python -m budget_app -help` 로 전체 도움말을 확인하세요.          # 종료 코드 2
```

어떤 경우에도 `Traceback (most recent call last)` 은 출력되지 않습니다.

---

## 7. `update` 는 옵션 기반 고정 방식

`update` 는 다른 명령과 달리 **대화형 `input()` 을 전혀 쓰지 않습니다.** CLI 에서 옵션으로 지정한 필드만 바꾸며, 지정하지 않은 필드는 기존 값을 그대로 유지합니다.

```bash
python3 -m budget_app update -id TX-000001 [-date YYYY-MM-DD] [-type income|expense] \
        [-category NAME] [-amount 금액] [-memo "텍스트"] [-tags "a,b"]
```

| 동작 | 결과 |
|------|------|
| `-id` 를 숫자만(`1`) 또는 `tx-1` 로 적어도 됨 | `TX-000001` 로 정규화 (`normalize_transaction_id`) |
| 옵션을 하나도 안 준 경우 | `[오류] 수정할 항목이 하나도 지정되지 않았습니다.` + 예시 힌트 (종료 코드 1) |
| 없는 ID | `[오류] 해당 ID의 내역을 찾을 수 없습니다: TX-999999` (종료 코드 1) |
| `-memo ""` | 메모를 빈 문자열로 지움 |
| `-tags ""` | 태그를 모두 제거 |
| 검증 실패(금액 -5, 미등록 카테고리 등) | 아무것도 저장하지 않고 `[오류]`/`[힌트]` |
| 성공 시 저장 방식 | 전체 목록을 `.tmp` 에 쓰고 `os.replace` 로 **원자적 교체** |

`delete` 도 같은 원자적 교체 경로(`TransactionRepository.delete` → `save_all` → `write_jsonl` → `atomic_write_text`)를 탑니다.

---

## 8. CSV 입출력 스키마 (고정)

### 8.1 스키마

| 열 | 헤더 | 형식 | 비고 |
|----|------|------|------|
| 1 | `date` | `YYYY-MM-DD` | |
| 2 | `type` | `income` \| `expense` | `수입`/`지출` 별칭도 허용 |
| 3 | `category` | 카테고리 이름 | 소문자 정규화, 형식 검증 |
| 4 | `amount` | 양의 정수 | `12,000` 처럼 쉼표 허용 |
| 5 | `memo` | 문자열 | 쉼표·따옴표 포함 시 CSV 규칙대로 인용(`"..."`) |
| 6 | `tags` | 태그 목록 | **한 셀 안에서 `;` 로 구분** (예: `점심;외식`). 빈 값 허용 |

- 인코딩 **UTF-8**, 첫 줄 헤더 포함, 줄바꿈 `\n`. (`import` 는 BOM 이 붙은 UTF-8 도 읽음)
- 스키마는 `models.CSV_HEADER = ("date", "type", "category", "amount", "memo", "tags")` 로 상수 고정.

### 8.2 `export`

- `-month YYYY-MM` 또는 `-from YYYY-MM-DD` + `-to YYYY-MM-DD` 중 **하나 이상 필수**. 둘 다 없으면 `[오류] 내보내기 범위를 지정해야 합니다.` (종료 코드 1), `-from` 만/`-to` 만 주면 각각 오류.
- `-month` 와 `-from/-to` 를 함께 주면 교집합.
- 정렬: 날짜 오름차순, 같은 날짜는 ID 오름차순. 대상이 0건이어도 헤더만 있는 CSV 파일을 만듭니다.
- `-out` 생략 시 현재 디렉터리에 `budget_export_<월 또는 기간>_<YYYYMMDD-HHMMSS>.csv`.
- 파일 쓰기도 `.tmp` → `os.replace` 원자적.

### 8.3 `import`

- 경로는 위치 인자(`import dec.csv`) 또는 `-file dec.csv`/`-in dec.csv`/`--file`/`--in`.
- 헤더가 정확히 `date,type,category,amount,memo,tags` 순서여야 함(공백·대소문자 관대). 다르면 `[오류] CSV 헤더가 스키마와 다릅니다`.
- **행 단위 검증**: 잘못된 행은 건너뛰고 `[경고] N행: 사유` 를 출력하며, 정상 행은 모두 등록합니다. 전부 오류거나 데이터 행이 없으면 종료 코드 1.
- CSV 에만 있는 카테고리는 **자동 등록**하고 `새 카테고리 자동 등록: ...` 로 알립니다.
- 중복 내역은 자동 제거하지 않습니다(같은 파일을 두 번 가져오면 두 번 등록).
- 등록된 내역은 새 ID(`TX-...`)를 받습니다.

---

## 9. 오류 처리 및 종료 코드

| 종료 코드 | 의미 | 예 |
|:---:|------|----|
| `0` | 정상 종료 (`-help`, 데이터 없는 달 요약 포함) | 모든 성공 경로 |
| `1` | 일반 오류 — `ValidationError`, `NotFoundError`, `CategoryInUseError`, `StorageError`, 예상치 못한 예외 | 잘못된 날짜, 없는 ID, 사용 중 카테고리 삭제, 디스크 오류 |
| `2` | CLI 사용법 오류 — `UsageError` (argparse 오류) | 알 수 없는 명령/옵션, `-limit abc`, 필수 옵션 누락, 명령 미지정 |
| `130` | 사용자 취소 (`Ctrl+C` / 대화형 입력 EOF) | `add` 입력 중단 |

- 형식은 항상 두 줄: **`[오류] 원인`** → **`[힌트] 해결 방법`** (표준 오류 stderr 로 출력, 일반 출력은 stdout).
- 예외 계층(`errors.py`): `BudgetAppError(message, hint, exit_code)` → `ValidationError`, `UsageError`, `NotFoundError`, `CategoryInUseError`, `StorageError`, `OperationCancelled`. 모든 메시지가 `hint` 를 가지므로 사용자는 "무엇이 잘못됐고 어떻게 고치는지"를 함께 봅니다.
- 최후의 안전망: `@handle_errors` 가 `Exception` 전체를 잡아 `[오류] 예상치 못한 오류가 발생했습니다: ...` + `[힌트]` 로 바꿉니다. 상세 내용은 `logs/app.log` 에만 남습니다. **Traceback 은 어떤 경로로도 콘솔에 나오지 않습니다.**
- `BudgetArgumentParser.error()` 를 오버라이드해 argparse 의 기본 오류 출력도 같은 형식으로 통일했습니다.

---

## 10. 설계 이유와 코드 매핑

### 10.1 제너레이터(`yield`) 스트리밍

| 항목 | 설명 |
|------|------|
| 어디에 | `storage.iter_jsonl(path)` → `TransactionRepository.iter_all()` / `CategoryStore.iter_all()` / `BudgetStore.iter_all()` / `RecurringStore.iter_all()` 이 모두 `Iterator[...]` 제너레이터 |
| 어떻게 | 파일을 `for line in fp` 로 한 줄씩 읽어 `json.loads` → `yield`. 호출자가 소비하는 만큼만 파일을 읽고, 소비를 멈추면 파일 핸들도 `with` 블록 종료 시 정리 |
| 소비 방식 | `service.list_transactions` 는 `heapq.nlargest(limit, repo.iter_all(), key=...)` 로 **한 번의 순회, O(k) 메모리**로 상위 N건을 뽑음. `search_transactions` 는 제너레이터 식 `(tx for tx in repo.iter_all() if _matches(tx))` 로 필터 파이프라인을 만들고 정렬/`nlargest` 만 함. `summary` 는 한 번 순회하며 누적. `count()`, `category_usage()` 도 스트리밍 집계 |
| 왜 | 내역이 수만 건으로 늘어도 `list`·`search`·`summary` 가 파일 전체를 리스트로 메모리에 올리지 않습니다. 또 저장 형식(JSONL)의 "한 줄 = 한 레코드" 특성 덕분에 한 줄이 깨져도 그 줄만 건너뛰고 계속 읽을 수 있습니다 |
| 테스트 | `test_iter_jsonl_is_generator_and_skips_corrupt_lines`, `test_repository_streaming_roundtrip_and_skips_broken_record` (`inspect.isgenerator` 확인) |

> 원자적 일괄 변경(`update`/`delete`/`add`/`import`/`apply_recurring`)은 전체를 다시 써야 하므로 `load_all()` 로 모은 뒤 `save_all()` 로 원자적 교체합니다. 읽기 명령은 전부 스트리밍 경로를 사용합니다.

### 10.2 데코레이터로 공통 관심사 분리

| 데코레이터 | 적용 위치 | 하는 일 | 매핑 |
|-----------|-----------|---------|------|
| `@handle_errors` | `cli.cmd_add` ~ `cmd_recurring_apply` 16개 핸들러 전부 | `BudgetAppError` → `[오류]/[힌트]` + `exit_code` 반환, `KeyboardInterrupt` → 130, 그 외 `Exception` → Traceback 없이 1 | `decorators.handle_errors` (`decorators.py:52`) |
| `@log_execution` | CLI 핸들러 16개 + `BudgetService` 공개 메서드 전체 | 호출 시작 `→ 함수(인자)`, 정상 반환 `← 함수 반환: ...`, 예외 `✗ 함수 실패: ...` 를 `budget_app` 로거에 INFO 로 기록 | `decorators.log_execution` (`decorators.py:97`) |
| `@measure_time` | `BudgetService` 공개 메서드 전체 (가장 바깥 데코레이터) | `time.perf_counter()` 로 소요 시간 측정 → DEBUG 로그 `⏱ 함수 실행 시간: 0.123ms` + 래퍼의 `last_elapsed_ms` 속성에 저장 | `decorators.measure_time` (`decorators.py:115`) |

- 적용 예:

```python
# service.py
@measure_time
@log_execution
def add_transaction(self, date_value, type_value, category, amount, memo="", tags=None) -> Transaction:
    ...
```

- 왜: 검증·예외 메시지 변환·로그·시간 측정은 도메인 로직과 무관한 **횡단 관심사**입니다. 핸들러/메서드마다 try/except 와 로그 코드를 반복하면 본문이 묻히고 한 곳을 빠뜨리기 쉽습니다. 데코레이터로 분리해 핸들러는 `return service.xxx(...)` 한 줄 수준으로 유지했습니다.
- 모든 데코레이터는 `functools.wraps` 로 `__name__/__doc__/__qualname__` 을 보존합니다. 로거에는 `NullHandler` 를 기본 부착해(라이브러리 관례) 로깅이 설정되지 않은 테스트·임베딩 환경에서 `logging.lastResort` 가 stderr 로 Traceback 을 찍지 않도록 했습니다.
- 테스트: `DecoratorTests` 11개 — 오류 형식/종료 코드, 예상치 못한 예외의 Traceback 금지, KeyboardInterrupt 130, 로그 내용, `last_elapsed_ms`, 메타데이터 보존, 서비스 메서드 계측 확인.

### 10.3 타입 힌트와 `dataclass`

- 전 파일 `from __future__ import annotations` + 모든 공개 함수/메서드의 인자·반환 타입 표기. `TransactionType = Literal["income", "expense"]`, `Iterator[Transaction]`, `list[str]`, `Path | str` 같은 3.10+ 문법 사용.
- `@dataclass(slots=True)` 로 `Transaction`·`Category`·`Budget`·`RecurringRule`·`Summary` 와 결과 객체(`ExportResult`, `ImportResult`, `RecurringApplyResult`, `CategoryRemovalResult`) 정의 — `__init__`/`__eq__`/`__repr__` 자동 생성 + `__slots__` 로 필드 오타(`tx.amout`)를 즉시 `AttributeError` 로 잡고 메모리도 절약.
- `from_dict()` 는 저장 파일에서 읽은 신뢰할 수 없는 값도 검사해 `ValueError` 를 던지고, 저장소는 그 레코드만 건너뜁니다.
- 왜: 저장소·서비스·포맷터·CLI 가 같은 필드 계약을 공유하므로 계층 사이에서 dict 키를 직접 주고받지 않아도 되고, IDE/mypy 같은 정적 도구가 인터페이스 불일치를 미리 알려 줍니다. `Summary.usage_percent`, `Summary.is_over_budget` 처럼 파생 계산을 모델 프로퍼티로 두어 "예산 초과" 기준이 한 곳에만 있습니다.

### 10.4 원자적 저장 (`.tmp` → `os.replace`)

- 위치: `storage.atomic_write_text`(`storage.py:86`), 모든 JSONL 은 `write_jsonl` 을 통해 이를 사용. 백업 ZIP 도 `*.zip.tmp` → `os.replace`.
- 절차: ① 같은 폴더에 `<파일명>.tmp` 열기 → ② 전체 내용 쓰기 → ③ `flush()` + `os.fsync()` → ④ `os.replace(tmp, 원본)` (같은 파일 시스템에서 원자적 이름 바꾸기) → ⑤ 실패(OSError 등) 시 `.tmp` 삭제 후 `StorageError` 를 던지고 **원본은 손대지 않음**.
- 왜: `open(원본, "w")` 로 직접 덮어쓰면 쓰다가 정전·강제 종료·디스크 가득 참이 났을 때 파일이 반쪽으로 남아 전체 내역이 깨집니다. `.tmp` 에 완성본을 만든 뒤 한 번에 이름을 바꾸면 "이전 완성본" 또는 "새 완성본" 둘 중 하나만 존재하게 됩니다.
- 테스트: `test_atomic_write_failure_keeps_original_and_removes_tmp`, `test_atomic_write_generator_error_keeps_original`, `test_update_transaction_atomic_replace_failure_keeps_original`, `test_export_failure_cleans_tmp` (모두 `os.replace` 에 `OSError` 를 주입해 원본 보존·`.tmp` 정리를 확인).

### 10.5 외부 라이브러리 없는 한글 폭 정렬 테이블

- `formatter.display_width`(`formatter.py:41`)가 `unicodedata.east_asian_width` 로 전각(W/F) 2칸, 결합 문자 0칸, 나머지 1칸을 계산하고 `pad()` 가 표시 폭 기준으로 공백을 채워 박스 테이블의 모든 줄이 같은 폭이 되게 합니다.
- `render_summary` 는 예산 사용률을 `[██████░░░░]` 막대(`render_bar`)와 퍼센트로 표시하고, `총지출 > 예산` 이면 `[경고] 예산 초과! N원 초과했습니다.` 를 출력합니다.
- `truncate` 는 폭이 넘는 셀을 `…` 로 줄입니다(태그·메모가 아주 길 때 사용).
- 테스트: `FormatterTests` 7개 — 한글/결합 문자 폭, 정렬, 말줄임, 요약/경고/막대, 모든 줄의 표시 폭 동일성.

### 10.6 기본 카테고리 자동 생성 — 안 A 채택

- **안 A**: 최초 실행(`categories.jsonl` 부재) 시 `food, transport, rent, salary, etc` 5개를 자동 생성하고, 이후에는 사용자가 지운 기본 카테고리를 되살리지 않습니다.
- 구현: `CategoryStore.ensure_defaults`(`storage.py:305`) ← `BudgetService.__init__` (`service.py:136`) 이 모든 명령에서 서비스를 만들 때 호출.
- 대안(안 B: 기본 카테고리를 항상 강제·삭제 불가)은 사용자가 자기 생활에 맞게 목록을 줄이지 못해 채택하지 않았습니다.
- 테스트: `test_default_categories_created_on_first_run`, `test_category_store_ensure_defaults_only_once`, `test_removed_default_category_is_not_recreated`.

### 10.7 반복 내역(보너스) 세부

- `recurring add` 는 금액·카테고리·유형·일(1~31)을 `add` 와 같은 검증 함수로 확인.
- `recurring apply -month YYYY-MM` 은 규칙마다 `applied_months` 를 확인해 **그 달에 한 번만** 생성하고, 말일 초과 일은 `calendar.monthrange` 로 보정합니다.
- 카테고리 삭제(`category remove`)는 내역뿐 아니라 **반복 규칙의 카테고리 사용도 막고**, `-replace` 시 함께 옮깁니다.

### 10.8 요구사항 → 코드 파일·함수명 매핑

| 요구사항 | 파일 | 클래스 / 함수 |
|----------|------|----------------|
| `Transaction`·`Budget`·`Category`·`RecurringRule` dataclass + 타입 힌트 | `budget_app/models.py` | `Transaction`(25), `Category`(85), `Budget`(103), `RecurringRule`(123), `Summary`(174), 각 `to_dict`/`from_dict` |
| `@handle_errors`·`@log_execution`·`@measure_time` | `budget_app/decorators.py` | `handle_errors`(52), `log_execution`(97), `measure_time`(115) |
| 도메인 예외 + 힌트 + 종료 코드 | `budget_app/errors.py` | `BudgetAppError`(30), `ValidationError`(42), `UsageError`(49), `NotFoundError`(56), `CategoryInUseError`(63), `StorageError`(70), `OperationCancelled`(77) |
| `TransactionRepository` + `yield` 스트리밍 | `budget_app/storage.py` | `iter_jsonl`(51), `TransactionRepository.iter_all`(191), `load_all`(199), `count`(203), `next_id`(216), `save_all`(222), `add`(226), `add_many`(232), `find`(240), `update`(246), `delete`(258) |
| `CategoryStore`·`BudgetStore`(+`RecurringStore`, `MetaStore`) | `budget_app/storage.py` | `CategoryStore`(274) `ensure_defaults`(305) `add`(316) `remove`(330) / `BudgetStore`(342) `get`(364) `set`(373) / `RecurringStore`(384) / `MetaStore`(127) |
| `.tmp` 쓰기 후 `os.replace` 원자적 교체 | `budget_app/storage.py` | `atomic_write_text`(86), `write_jsonl`(114) |
| `BudgetService` 비즈니스 로직·입력 검증 | `budget_app/service.py` | `BudgetService`(133): 검증 `parse_date`(149) `parse_amount`(180) `normalize_type`(209) `normalize_tags`(220) `normalize_category_name`(251) `normalize_transaction_id`(299) |
| `add` | `budget_app/cli.py` → `service.py` | `_prompt`(75), `cmd_add`(114) → `BudgetService.add_transaction`(317), `require_category`(342) |
| `list` (최신순, `-limit` 기본 20, 스트리밍) | `cli.py` / `service.py` | `cmd_list`(137) → `list_transactions`(355) (`heapq.nlargest`), `count_transactions`(370) |
| `search` (`-from -to -category -type -q -tag`) | `cli.py` / `service.py` | `cmd_search`(152) → `search_transactions`(376) |
| `summary` (`-month -top`, 예산 사용률, 데이터 없음) | `cli.py` / `service.py` / `formatter.py` | `cmd_summary`(174) → `summary`(478) → `render_summary`(178) |
| `budget set` / `show`(+`list`) | `cli.py` / `service.py` | `cmd_budget_set`(184) `cmd_budget_show`(193) `cmd_budget_list`(208) → `set_budget`(521) `get_budget`(533) `list_budgets`(538) |
| `category add / list / remove` (사용 중 차단·대체) | `cli.py` / `service.py` | `cmd_category_add`(221) `cmd_category_list`(230) `cmd_category_remove`(241) → `add_category`(546) `list_categories`(557) `category_usage`(562) `remove_category`(571) |
| `update` (옵션 고정) | `cli.py` / `service.py` | `cmd_update`(256) → `update_transaction`(426) |
| `delete` | `cli.py` / `service.py` | `cmd_delete`(275) → `delete_transaction`(468) |
| `export` / `import` (CSV 스키마 고정) | `cli.py` / `service.py` | `cmd_export`(285) → `export_csv`(631) / `cmd_import`(299) → `import_csv`(700) |
| `backup` (타임스탬프 ZIP) | `cli.py` / `service.py` | `cmd_backup`(318) → `backup`(811) |
| `recurring add / list / apply` | `cli.py` / `service.py` | `cmd_recurring_add`(328) `cmd_recurring_list`(348) `cmd_recurring_apply`(358) → `add_recurring`(880) `list_recurring`(906) `apply_recurring`(911) |
| 정렬된 콘솔 테이블 | `budget_app/formatter.py` | `display_width`(41), `pad`(67), `render_table`(84), `render_transactions`(167), `render_summary`(178), `render_categories`(226), `render_recurring`(237) |
| argparse 단일/이중 대시·오류 통일·진입점 | `budget_app/cli.py` / `__main__.py` | `BudgetArgumentParser`(34), `_add_help_option`(41), `_add_data_dir_option`(49), `build_parser`(378), `configure_logging`(512), `main`(542), `__main__.py` → `sys.exit(main())` |

> 괄호 안 숫자는 작성 시점의 `budget_app/*.py` 정의 시작 줄 번호입니다(`grep -n "def "` 기준으로 재확인 가능).

---

## 11. 테스트

```bash
# 프로젝트 루트에서
python3 -m unittest discover -s tests -v
# 또는
python3 -m unittest tests.test_budget_app -v
```

실행 결과(요약):

```
Ran 97 tests in 1.3s
OK
```

| 테스트 클래스 | 개수(대략) | 검증 내용 |
|---------------|:---:|-----------|
| `ModelTests` | 5 | 직렬화 왕복, 잘못된 레코드 거부, `Summary` 파생 값, 상수 |
| `StorageTests` | 14 | 원자적 쓰기 성공/실패 시 원본 보존과 `.tmp` 정리, 제너레이터 여부, 손상 줄·깨진 레코드 건너뛰기, ID 재사용 방지, 기본 카테고리 1회 생성, 예산 덮어쓰기, 메타 시퀀스 복구 |
| `ServiceTransactionTests` | 20 | 기본 카테고리 생성, 등록·검증 14종, 최신순/`-limit`, 검색 필터 13종·검증, 요약·TOP N·데이터 없음, 예산 사용률·초과 계산, 예산 영구 저장, `update` 부분 수정·오류 시 원본 유지·교체 실패 시 원본 유지, `delete`, 카테고리 추가/사용량/사용 중 차단/`-replace` 대체, 지운 기본 카테고리 비복원 |
| `ServiceIOTests` | 12 | `export` 범위 필수·스키마·기간·교집합, `import` 왕복·새 카테고리 자동 등록·BOM·잘못된 행 건너뛰기·전부 오류/헤더만/빈 파일/헤더 불일치/파일 없음/폴더/비 UTF-8, 내보내기 실패 시 `.tmp` 정리, 백업 ZIP 내용·manifest SHA-256·실제 복원·커스텀 폴더 |
| `ServiceRecurringTests` | 4 | 반복 규칙 검증, 적용·중복 방지·다른 달 적용, 말일 보정(2월 28일·윤년 2월 29일·4월 30일), 규칙 없음/잘못된 월 |
| `DecoratorTests` | 11 | `handle_errors`(도메인 예외·사용자 종료 코드·기본 힌트·예상치 못한 예외 Traceback 금지·KeyboardInterrupt 130·성공 통과), `log_execution`, `measure_time`, `wraps` 보존, 서비스 계측 |
| `FormatterTests` | 8 | 전각/결합 문자 폭, 정렬, 말줄임, 금액 표기, 막대, 테이블 모든 줄 동일 폭, 요약·경고·TOP, 예산/카테고리/반복 테이블 |
| `CliInProcessTests` | 18 | `main(argv)` 직접 호출: 대화형 `add`(정상·기본값·재입력·EOF 130), `list`(빈 목록·`-limit`·이중 대시), 전역 `-data-dir` 위치, `search`, `summary`·예산 초과 경고·`budget show` 오류, 카테고리 흐름, `update`/`delete`, `export`/`import`(위치 인자·`-file`·누락·경고), `backup`·`recurring`, `-help` 4종·사용법 오류(2)·Traceback 없음, 기본 `./data` 상대 경로, 로그 파일 생성, 단일/이중 대시 파싱 동등성 |
| `CliSubprocessTests` | 5 | 실제 `python -m budget_app` 서브프로세스: `add`(stdin 파이프)→`list`→`budget set`→`summary` 종단 간, 저장 파일 3종 생성 확인, `-help` 종료 코드 0, 오류 10종 전부 종료 코드 ≠ 0 + `[오류]`/`[힌트]` + Traceback 부재, EOF 130, `export`/`import`/`backup`/`recurring` |

| 합계 | **97** | |

수동 CLI 검증도 실제 터미널에서 수행했습니다(6.2·6.3 절의 출력은 실제 실행 결과). 그 밖에 `-help`/하위 명령 `-help`, `-data-dir` 를 명령 앞·뒤에 둔 경우, `-id` 숫자 축약, `budget list`, `category list`, `-limit 0` 오류, 없는 ID 삭제·수정, 범위 없는 `export`, 잘못된 명령·정수 옵션, `add` EOF(종료 코드 130)까지 확인했습니다.

---

## 12. 한계와 개선 아이디어

- **단일 사용자·단일 프로세스 로컬 CLI 전제**입니다. 파일 잠금(`fcntl`/`msvcrt`)이 없어 같은 데이터 폴더에 두 프로세스가 동시에 쓰면 마지막 쓰기가 이깁니다. 개선: `data/.lock` 파일 잠금.
- `import` 는 중복 내역을 자동으로 걸러내지 않습니다. 개선: `-skip-duplicates` 옵션(날짜·유형·카테고리·금액·메모·태그 동일 시 건너뛰기).
- 백업은 `data/backups/` 에 쌓이기만 하고 자동 정리는 하지 않습니다. 개선: `backup list`/`restore`/오래된 백업 정리.
- 반복 규칙의 중지·수정(`recurring disable`/`update`)과 규칙별 종료월은 아직 CLI 로 노출하지 않았습니다(모델에는 `active`, `applied_months` 가 이미 있음).
- 통화는 원화 단일, 기간 필터는 날짜 문자열 비교(`YYYY-MM-DD`)로 충분하지만 여러 통화가 필요하면 모델에 `currency` 필드를 추가해야 합니다.

---

## 13. 요구사항 자체 점검 체크리스트

- [x] Python 3.10+ 표준 라이브러리만 사용(외부 패키지 0개)
- [x] JSONL 3개 이상 파일 영구 저장(`transactions.jsonl`, `categories.jsonl`, `budgets.jsonl`, + `recurring.jsonl`, `meta.json`)
- [x] 기본 저장 폴더 `./data`, 모든 명령 `-data-dir`/`--data-dir` 변경 가능
- [x] 최소 3개 모듈 분리(9개) + 최소 2개 클래스(`Transaction`, `Category`, `Budget`, `RecurringRule`, `TransactionRepository`, `CategoryStore`, `BudgetStore`, `RecurringStore`, `BudgetService`, `BudgetArgumentParser` 등)
- [x] `yield` 제너레이터 스트리밍 읽기 + `.tmp` 쓰기 후 `os.replace` 원자적 교체
- [x] 단일 대시/이중 대시 옵션 동시 지원, `-help`/`--help`/`-h`
- [x] Traceback 금지, `[오류]` + `[힌트]`, 오류 시 exit code ≠ 0 / 정상 0
- [x] 필수 10개 기능 + 보너스 4종(백업, 반복 내역, 정렬 테이블, 원자적 저장)
- [x] `update` 옵션 기반 고정, `export` 는 `-month` 또는 `-from`+`-to` 필수, CSV 스키마 고정
- [x] 기본 카테고리 자동 생성 **안 A** 채택 및 README 명시
- [x] `README.md`(실행법·저장 형식·예시·아키텍처·설계 이유·코드 매핑), `tests/test_budget_app.py`(97개) 실제 실행 검증
- [x] `.gitignore` 로 `data/`, `backups/`, `*.tmp`, `__pycache__` 등 실행 산출물 커밋 제외
