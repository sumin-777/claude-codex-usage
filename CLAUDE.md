# CLAUDE.md

이 저장소를 고칠 때 알아야 할 것들. 사용법은 README.md 를 보라.

## 구조

`claude-usage.py` 는 **빌드 산출물이다. 직접 고치지 마라.** `src/` 를 고치고 빌드한다.

```
src/collect.py      트랜스크립트 파싱·집계. 단독 실행도 됨
src/server.py       대시보드 서버 + 증분 스캔 + CLI. @@CORE@@, @@HTML@@ 자리표시자
src/dashboard.html  화면. 문서 골격(<html>/<head>/<body>) 없이 본문만
src/merge.py        여러 JSON 을 미리 합치는 보조 스크립트 (본체와 독립)
build.py            src/ → claude-usage.py
```

```bash
python3 build.py
```

`build.py` 는 `src/collect.py` 에서 `import argparse` 부터 `def main():` 직전까지를
잘라 `@@CORE@@` 에 넣는다. 그 구간의 함수 이름을 바꾸면 `server.py` 가 깨진다.
바꾼 뒤에는 반드시 빌드하고 커밋해야 배포본에 반영된다.

## 밟으면 아픈 것들

### 1. 날짜는 반드시 UTC 기준으로 계산한다

`new Date("2026-09-10T00:00:00")` 은 **로컬**로 파싱되는데 `toISOString()` 은
**UTC**로 되돌린다. UTC+9(한국)에서는 하루를 더해도 같은 날짜가 나온다.

```js
// 절대 이렇게 쓰지 마라 — UTC+9 에서 무한루프
var d = new Date(iso + "T00:00:00");
d.setDate(d.getDate() + n);
return d.toISOString().slice(0, 10);
```

이 버그로 기간 축 생성 루프가 끝나지 않아 브라우저 탭이 통째로 멈췄다.
`dashboard.html` 의 `dayParse` / `dayKey` / `dayAdd` / `weekdayOf` / `todayKey` 를 쓰고,
새 날짜 코드를 직접 쓰지 마라. 축 생성 루프에는 전진하지 않으면 빠져나오는
안전장치가 있다 — 제거하지 마라.

### 2. 테스트 환경이 UTC면 위 버그가 안 잡힌다

개발 샌드박스는 대개 UTC라 통과한다. 타임존을 바꿔서 확인해야 한다.

```js
await browser.newPage({ timezoneId: 'Asia/Seoul' })
```

최소한 `Asia/Seoul`(UTC+9), `UTC`, `America/Los_Angeles`(음수 오프셋),
`Pacific/Kiritimati`(UTC+14)에서 기간 버튼 전부를 눌러본다.

### 3. Python 3.6 문법만 쓴다

배포 대상에 Python 3.6 서버가 있다. 금지:

- `from __future__ import annotations`
- `datetime.fromisoformat` — `collect.py` 의 `parse_ts` 가 직접 파싱한다
- `str | None` 같은 3.10 어노테이션
- 대입 표현식(`:=`), f-string `=` 지정자

확인: `python tests/run.py` 는 3.6 이면 실제로 컴파일하고, 그 밖의 버전에서는 AST 로 흉내만 낸다
(3.12 는 3.6 에서 안 되는 문법도 받아준다). 진짜 3.6 확인은 GitHub Actions 의 python:3.6 컨테이너가 매 push 마다 한다.
로컬에서 더 보고 싶으면 `pip install vermin && vermin -t=3.6 claude-usage.py`.

### 4. `src/dashboard.html` 에 삼중따옴표(`"""`)를 넣지 마라

`server.py` 가 `PAGE = r"""..."""` 로 통째로 박는다. `build.py` 가 검사해서 막지만,
넣으면 빌드가 실패한다.

### 5. 스캔이 요청을 막으면 안 된다

`~/.claude/projects` 가 4GB인 사용자가 있다. 전체 파싱은 분 단위다.

- `collect_all()` 은 **절대 스캔을 기다리지 않는다.** 가진 것을 즉시 돌려주고,
  없으면 `scanning: true` 로 응답한다. 화면은 "스캔 중"을 띄우고 폴링한다.
- 스캔은 `_start_scan()` 을 통해 **동시에 하나만** 돈다. 이걸 어기면 4GB 파싱이
  여러 개 겹쳐 메모리를 먹고 PC가 멈춘다.
- 재스캔 간격은 `_rescan_interval()` 이 지난 스캔 시간의 10배로 늘린다.
  고정 30초로 되돌리면 스캔이 쉬지 않고 돌아 CPU를 계속 문다.

### 6. 캐시는 프로젝트 폴더당 파일 하나

세션 파일마다 캐시를 만들면 수천 개가 되고, Windows Defender 가 하나씩 검사해
첫 스캔이 크게 느려진다. `_load_dir_cache` / `_save_dir_cache` 단위를 유지하라.
변경 없는 항목은 **다시 쓰지 않는다** (`_dir_entries` 의 reused 분기).

### 7. 중복 제거를 빼면 조용히 과다 집계된다

세션을 재개하거나 분기하면 같은 assistant 응답이 여러 파일에 중복 기록된다.
키는 `message.id` + `requestId`. 에러가 안 나고 숫자만 부풀기 때문에 눈치채기 어렵다.

### 8. 증분 결과는 전체 파싱과 일치해야 한다

파싱·집계를 건드렸으면 두 경로를 비교하라. 한 번도 어긋난 적이 없다.

```python
a = cu.build_payload(ns)                 # 전체
b = cu.build_payload_incremental(ns)     # 증분
strip = lambda d: {k: v for k, v in d.items() if k not in ("generated_at", "source")}
assert strip(a) == strip(b)
```

새 레코드 1건을 붙였을 때 토큰이 정확히 그만큼만 느는지도 확인한다.

Claude Code 세션이 도는 중이면 **두 호출 사이에 새 레코드가 들어와서 이 비교가 그 자체로
어긋난다.** 버그로 단정하기 전에 증분 → 전체 → 증분을 연달아 돌려 보라. 세 값이 단조 증가만
하면 실시간 유입이다. 셋이 같게 나오는 조용한 때 다시 비교하면 된다.

### 9. `--stop` 은 응답을 확인한 뒤에만 끈다

데몬이 `server.json` 을 못 지우고 죽으면(띄운 앱과 함께 강제 종료되는 경우 등) Windows 는
그 pid 를 곧 다른 프로세스에 다시 준다. 확인 없이 `taskkill /F` 하면 엉뚱한 프로세스가
죽는다. `do_stop` 은 기록된 포트가 `/api/ping` 에 응답하고 그 pid 가 python 일 때만
끈다 — 이 확인을 빼지 마라.

반대로 **살아 있는 인스턴스는 누가 띄웠든 끈다.** `--daemon` / `--stop` 은 `--port` 를
줘도 `server.json` 에 기록된 인스턴스를 잡는다. 사용자가 띄워 둔 데몬(외부 수신 포함)을
검증하다가 끄지 않도록 아래 체크리스트 4번을 지켜라.

## 데이터 규약

수집 JSON 은 `schema: 2`. 형식은 README 참고. 키 약어는
`i` 입력 / `o` 출력 / `cw` 캐시 쓰기 / `cr` 캐시 읽기 / `m` 메시지 / `s` 세션.
`cw1`·`cw5` 는 `cw` 중 1시간/5분 캐시 쓰기, `th` 는 `o` 중 thinking 토큰이다.
**셋 다 부분집합이라 합계에 더하지 않는다** — `bucket_total()` 은 `i+o+cw+cr` 다.
더하면 에러 없이 모든 수치가 부풀어 오른다.

**형식을 바꾸면 `schema` 를 올리고** 받는 쪽 검사를 전부 같이 고친다 —
`ingest()`(dashboard.html), `save_snapshot()`·`load_remote()`(server.py), `merge.py`.
이미 배포된 머신들이 옛 형식을 보내온다. 지금도 schema 1 을 받고, 없는 새 키는
`normalize_payload_usage()` 가 0 으로 채운다.

schema 2의 선택 필드 `hourly`, `recent_sessions`, `codex`, `plan`, `limit_hits`, `claude_limits`는 순수 추가 필드다.
`hourly`는 Claude의 최근 8개 로컬 날짜 시간별 숫자 버킷이며 데이터가 없으면 생략한다. 주간 추정을 뺀 뒤로
화면은 이 필드를 쓰지 않지만 남겨 둔다 ― 한도 창(5시간·주간) 단위로 토큰을 잘라 1%당 토큰을 재는 데 쓰고,
빼려면 수집기 버전을 올려 배포된 머신을 전부 교체해야 한다. `codex`는
숫자와 OpenAI가 기록한 한도·플랜 라벨만, `recent_sessions`는 프로젝트별 최근 메인 세션
최대 5개의 활동 시각·컨텍스트 크기·메시지 수만 담고 세션 ID와 파일 정보는 담지 않는다. `plan`은 공개 가능한 요금제 라벨만,
`limit_hits`는 거절 시각·상태와 세션·프로젝트만 담는다. 프롬프트, 코드, 파일 경로,
이메일, 이름, 계정·조직 ID는 절대 담지 않는다. 선택 필드는 데이터가 없으면 생략한다.
`claude_limits`는 상태줄이 받은 5시간·주간 퍼센트·리셋 시각과 기록 시각만 담는다.
`get_usage` 로 받았으면 선택 필드 `scoped`(모델별 주간 한도: 라벨·%·리셋)와 `weekly_breakdown`(주간 한도 중 사용처별 몫: 라벨·%)이 붙는다.
라벨은 서버가 준 공개 이름(Fable, Claude Code, Cowork …)이다. 화면은 이 둘을 기본 접힌 "Claude 세부 한도"에 보여준다.
`claude_limits_history.jsonl`(같은 폴더)은 `_write_claude_limits` 가 값이 바뀔 때만 덧붙이는 로컬 이력이며
payload 에는 싣지 않는다. 중복은 파일 마지막 줄과 비교해 거른다(상태줄과 조회 스레드가 따로 쓰므로 메모리에 기대지 않는다).

증분 스캔의 행 캐시 형식을 바꿨으면 `CACHE_VERSION`(server.py)도 올린다. 안 올리면
낡은 캐시 행이 그대로 재사용돼 새 필드가 조용히 0 으로 남는다.

수집 JSON 에 필드를 더하거나 수집 규칙(프로젝트 이름 등)을 바꿨으면 `COLLECTOR_VERSION`(collect.py, 날짜)을
올린다. 대시보드는 불러온 머신 중 가장 새 값보다 낮거나 값이 없는 머신을 "옛 수집기"로 표시한다. payload 를
만드는 규칙이 바뀌면 `PAYLOAD_CACHE_VERSION`(server.py)도 올린다 ― 안 올리면 파일이 그대로일 때 옛 결과가 재사용된다.

## 숫자에 대한 태도

- 여기 수치는 **청구 기준도 구독 한도 기준도 아니다.** 그렇게 읽히게 쓰지 마라.
- 캐시 읽기가 총량의 90% 이상인 것은 정상이다. 총량만 크게 보여주고 끝내면
  오해를 부른다 — 화면에서 분리해 보여주는 이유다.
- 비용 단가는 내장하지 않는다. 자주 바뀌고 플랜마다 달라서, 그럴듯한 틀린 금액을
  보여주느니 사용자가 `--pricing` 으로 직접 주게 한다.
- Claude 한도 %는 추정하지 않는다. Claude Code 에 물어 받은 실제값(`probe_claude_limits`)이나 상태줄 값만 보여준다.
  예전의 가중 토큰 + 앱 % 손 보정 추정은 실제값을 받게 되면서 뺐다.
- 예시 데이터를 실제 수치처럼 보이게 두지 마라. 배너로 명시한다.

## 화면 계측

화면 맨 아래에 `계산 …ms · 그리기 …ms · 머신 N · 일자 N …` 이 항상 뜬다.
느리다는 제보를 받으면 이 값과 `--diag` 출력을 먼저 확인하라. 추측하지 말 것.

```bash
python3 claude-usage.py --diag
```

## 검증 체크리스트

코드를 고쳤으면:

1. `python3 build.py` — 빌드 통과
2. `python tests/run.py` — 3.6 문법(3.6 실컴파일, 그 외 AST 최선 확인), project_name/human 한글 단위, 합성 트랜스크립트 전체=증분·1건 증가, hourly 합산 포함 병합, Node 가능 시 dashboard.html 함수 타임존 4곳을 검사. GitHub Actions도 매 push마다 python:3.6 컨테이너에서 같은 스크립트를 돌린다.
3. 타임존 4곳에서 기간 버튼 전부 (위 2번)
4. `--daemon` → `--status` → `--stop` 왕복. **먼저 `--status` 를 보고 떠 있는 인스턴스가
   있으면 건너뛴다** — 사용자 데몬을 끄게 된다(위 9번). `--stop` 로직만 볼 거면 `PIDFILE` 을
   임시 경로로 바꿔치고 가짜 프로세스만 대상으로 테스트한다.
5. 라이트/다크 양쪽 렌더 확인
