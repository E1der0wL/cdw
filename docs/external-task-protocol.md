# 외부 작업 입력 규약

작업의 **행동 → 외부 프로그램**에서 명령어와 작업 공간을 입력하고 전달 형식을 선택합니다. 기본값은 DuckDB입니다. 명령어는 한 줄로 작성합니다. 경로에 공백이 있을 때는 따옴표를 사용하세요. 예를 들어 `python3 "/opt/my reports/report.py"`를 그대로 등록할 수 있습니다.

## 파일과 환경변수

| 전달 형식 | `CDW_FORMAT` | 파일 경로 별칭 | 내용 |
|---|---|---|---|
| DuckDB | `duckdb` | `CDW_DB` | `result` 테이블 한 개 |
| CSV | `csv` | `CDW_CSV` | 헤더와 전체 행, 사용자가 지정한 구분자 |
| JSON | `json` | `CDW_JSON` | 열 이름을 키로 한 객체 배열 |
| CDW JSON | `cdw_json` | `CDW_JSON` | 기존 `cdw.table` v1 문서 |
| HTML | `html` | `CDW_HTML` | UTF-8 HTML 표 |
| TXT | `txt` | `CDW_TXT` | 헤더가 포함된 탭 구분 텍스트 |

- `CDW_FILE`은 전달 파일의 절대 경로입니다. 현재 형식의 별칭 하나만 같은 경로로 설정됩니다.
- `CDW_TABLE`은 DuckDB에서 `result`입니다. 나머지 형식에는 전달된 원본 또는 작업 이름을 사용하며 이름이 없으면 `result`입니다.
- `CDW_SEP`는 CSV와 TXT에만 있습니다. 탭은 실제 탭 문자로 전달되며 CSV 설정에서 `\t`로 입력할 수 있습니다.
- `CDW_TASK`는 작업 이름, `CDW_ID`는 이번 실행의 식별자입니다. **입력 없음**에서는 이 두 변수만 자동으로 추가합니다.
- GUI에서 `CDW_`로 시작하는 이름은 예약되어 있습니다. 작업에 저장한 다른 환경변수는 유지됩니다. 이 변수들은 자식 프로세스에만 적용됩니다.

### Python 예제

```python
import os
import duckdb

with duckdb.connect(os.environ["CDW_DB"], read_only=True) as db:
    print(db.execute("SELECT count(*) FROM result").fetchone()[0])
```

기존 프로그램이 인자를 받는다면 `python3 report.py "{input}"`처럼 경로 자리표시자를 사용할 수도 있습니다. 기존 셸 작업에서는 따옴표 없이 `{input}`을 사용합니다. CDW가 경로를 인용합니다. 한 줄 직접 실행에서는 셸 변수 치환을 하지 않으므로 프로그램 내부에서 환경변수를 읽으세요.

프로그램이 종료되면 CDW가 실행별 임시 파일을 삭제합니다. 실패와 취소 때도 정리합니다. 파일이 계속 필요하면 종료 전에 다른 경로에 복사하세요. 프로그램을 전경에서 실행하고, 종료 코드 0으로 성공을 알리세요. 표준 출력과 오류는 실행 로그에 남습니다. GUI에 등록한 작업은 시간과 출력 크기를 제한하지 않습니다.

## CDW JSON 형식 버전 1

파일은 BOM 없는 UTF-8 JSON 객체입니다. 수신 프로그램은 `protocol`과 `version`을 확인한 뒤 처리해야 합니다.

```json
{
  "protocol": "cdw.table",
  "version": 1,
  "run_id": "cc6f0cd0-cc39-449c-b6ae-f560ab0965e2",
  "table_name": "daily_usage",
  "collected_at": "2026-11-17T09:30:00+09:00",
  "columns": ["host", "amount", "day", "payload", "note"],
  "types": ["string", "decimal", "date", "binary", "string"],
  "rows": [
    ["host-a", "12345678901234567890.0001", "2026-11-17", {"$binary": "AP8="}, null]
  ]
}
```

`columns`와 `types`의 순서는 각 행의 값 순서와 같습니다. 조회한 컬럼명이 유지되며, 원본 DB 구현체의 자료형 이름은 아래의 안정적인 형식 이름으로 변환합니다. 빈 결과도 컬럼과 자료형을 포함하고 `rows`는 빈 배열입니다.

| 형식 이름 | JSON 값과 해석 |
| --- | --- |
| `integer` | JSON 정수. 수신 언어에서 큰 정수를 정확하게 읽어야 합니다. JavaScript의 `Number`만 사용하면 큰 정수의 정밀도가 손실될 수 있습니다. |
| `decimal` | 정확한 십진 문자열. 자릿수와 소수점 이하 값이 유지됩니다. |
| `float`, `number` | JSON 수. 유한하지 않은 값은 문자열 `NaN`, `Infinity`, `-Infinity`입니다. |
| `boolean` | JSON `true` 또는 `false`. |
| `string` | 문자열. |
| `date` | `YYYY-MM-DD` 문자열. |
| `datetime`, `time` | ISO 8601 문자열. 원본 값에 시간대가 있으면 UTC 오프셋을 포함하고, 없으면 시간대를 임의로 추가하지 않습니다. |
| `binary` | `{"$binary": "..."}` 객체. 값은 표준 Base64 문자열입니다. |
| `duration` | 원본 시간 간격의 문자열 표현. |
| `json` | 중첩 배열·객체·값. 중첩된 십진수, 시각, 바이너리에도 같은 값 변환을 적용합니다. DB의 JSON 문자열 값은 문자열로 보존됩니다. |

모든 형식에서 SQL `NULL`은 JSON `null`입니다. `run_id`는 실행 식별자이고, `collected_at`은 시간대가 포함된 스냅샷 시각입니다. 수집에 연결된 작업은 수집 대상 테이블 이름을 `table_name`으로 전달합니다. 특정 테이블을 대표하지 않는 독립 SQL 결과에서는 빈 문자열일 수 있습니다.

## CSV 입력

CSV는 BOM 없는 UTF-8이며 첫 행은 컬럼명입니다. 구분자는 작업 설정값을 사용하고, 줄바꿈은 LF입니다. 구분자·따옴표·줄바꿈을 포함하는 필드는 표준 CSV 인용 규칙을 적용합니다.

SQL `NULL`과 빈 문자열은 모두 빈 필드이므로 CSV로는 둘을 구분할 수 없습니다. 십진수와 날짜는 위 문자열 표현을 사용하고, 바이너리와 중첩 값은 JSON 표현으로 기록합니다. 자료형·실행 ID·테이블 이름·수집 시각 메타데이터가 필요하면 CDW JSON을 사용합니다.
