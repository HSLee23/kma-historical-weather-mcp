# KMA Historical Weather MCP Server

한국 기상청(KMA) **종관기상관측(ASOS) 과거 일별 관측자료**를 Claude Desktop, Cursor, Gemini CLI 같은 AI 어시스턴트에서 바로 조회하고 집계할 수 있게 해 주는 [Model Context Protocol](https://modelcontextprotocol.io) 서버입니다.

공개된 한국 날씨 MCP 서버는 대부분 초단기·단기·중기 **예보**만 다룹니다. 이 서버는 **1904년부터 어제까지의 관측값**과 기간 통계에 집중합니다.

## 기능

- **일별 관측값 조회**: 평균·최저·최고기온, 일강수량, 1시간 최다강수량, 평균습도, 풍속, 일조시간, 일사량, 적설, 일기현상
- **기간 통계 (최대 약 30년)**: 평균기온, 최고·최저기온과 발생일, 폭염일수, 열대야(근사) 일수, 영하일수, 결빙일수, 누적 강수량, 강수일수, 적설일수, 누적 일조·일사량
- **연도별·월별 비교와 평년값**: `group_by`로 한 번에 연도별(`year`), 연-월별(`month`), 1\~12월 여러 해 평균(`month_of_year`) 통계를 냅니다. 예를 들어 1991\~2020년 월별 평년값을 만들어 특정 해와 비교할 수 있습니다.
- **적산온도(degree-days)**: 기준온도(`base_temp_c`)를 주면 단순 평균법으로 계산합니다. 그룹별로도 나옵니다.
- **좌표로 가까운 관측소 찾기**: 농장·트랩·조사지점의 위경도를 주면 가까운 ASOS 관측소를 거리순으로 찾습니다. 조회 도구의 `location`에 `"33.45, 126.56"`처럼 좌표를 바로 넣어도 됩니다.
- **지역명 자동 변환**: `"서울특별시"`, `"제주시"`, `"경기도 수원시"`처럼 입력해도 지점번호로 바꿉니다. 목록에 없는 지점은 번호(`"108"`)로 직접 조회할 수 있습니다.
- **토큰 절약**: 원본 60여 개 필드 중 분석에 쓰는 값만 남기고, 빈 값은 키째 뺍니다. 긴 기간은 서버가 나눠서 동시에 요청합니다.

## 사전 준비: 공공데이터포털 인증키

1. [공공데이터포털](https://www.data.go.kr/)에 로그인합니다.
2. [기상청_지상(종관, ASOS) 일자료 조회서비스](https://www.data.go.kr/data/15059093/openapi.do)에서 **활용신청**을 합니다.
3. 마이페이지 → 데이터활용 → Open API에서 **일반 인증키**를 복사합니다. Encoding 키와 Decoding 키 모두 사용할 수 있습니다.

> 발급 직후에는 키가 등록되기까지 시간이 걸려 `SERVICE_KEY_IS_NOT_REGISTERED_ERROR`가 날 수 있습니다.

## 설치 및 연결

[`uv`](https://docs.astral.sh/uv/getting-started/installation/)가 설치되어 있어야 합니다.

```powershell
# Windows (PowerShell)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

설치 후 터미널을 새로 열어야 `uv` 명령이 인식됩니다.

### Claude Desktop (`claude_desktop_config.json`)

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

**방법 1. GitHub에서 바로 실행 (권장)**

```json
{
  "mcpServers": {
    "kma-historical-weather": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/HSLee23/kma-historical-weather-mcp.git",
        "python",
        "-m",
        "kma_historical_mcp"
      ],
      "env": {
        "KMA_API_KEY": "발급받은_인증키"
      }
    }
  }
}
```

**방법 2. 내려받은 폴더에서 실행 (개발용)**

`git clone`한 폴더의 절대경로를 `<저장소_경로>` 자리에 넣습니다.

```json
{
  "mcpServers": {
    "kma-historical-weather": {
      "command": "uv",
      "args": ["--directory", "<저장소_경로>", "run", "python", "-m", "kma_historical_mcp"],
      "env": {
        "KMA_API_KEY": "발급받은_인증키"
      }
    }
  }
}
```

경로 예시:
- macOS: `"/Users/username/projects/kma-historical-weather-mcp"`
- Windows: `"C:\\Users\\username\\projects\\kma-historical-weather-mcp"` (JSON에서는 역슬래시를 두 번 씁니다)

설정을 저장한 뒤 Claude Desktop을 완전히 종료(트레이 아이콘에서 종료)했다가 다시 실행하세요.

> 두 방법 모두 `python -m`으로 실행합니다. `kma-historical-mcp` 실행 파일(exe)을 쓰지 않으므로 Windows 보안정책이 서명 없는 exe를 막는 PC에서도 동작합니다.

### 문제 해결

| 증상 | 해결 |
|---|---|
| `'uv' 용어가 ... 인식되지 않습니다` | uv를 설치하고 터미널과 Claude Desktop을 다시 시작하세요. |
| Claude Desktop 로그에 `uv`를 찾을 수 없다고 나옴 | `"command"`에 전체 경로를 넣으세요. 경로 확인: PowerShell `(Get-Command uv).Source`, macOS `which uv` |
| `애플리케이션 제어 정책에서 이 파일을 차단했습니다 (os error 4551)` | 기관·회사 PC의 보안정책이 가상환경 안의 exe를 막은 것입니다. 위 설정처럼 `python -m`으로 실행하세요. `python.exe`까지 막혀 있으면 IT 담당자에게 허용을 요청해야 합니다. |
| `SERVICE_KEY_IS_NOT_REGISTERED_ERROR` | 활용신청 승인 여부를 확인하세요. 발급 직후라면 1\~2시간 뒤 다시 시도하세요. |

Claude Desktop 로그 위치: macOS `~/Library/Logs/Claude/`, Windows `%APPDATA%\Claude\logs\`

## 도구

### `get_historical_daily_weather`
특정 지점의 일별 관측값을 날짜별로 반환합니다.

| 인자 | 필수 | 설명 |
|---|---|---|
| `location` | ✓ | 지역명, 지점번호, 또는 `"위도, 경도"` (`"서울"`, `"제주시"`, `"184"`, `"33.45, 126.56"`) |
| `start_date` | ✓ | `YYYY-MM-DD` 또는 `YYYYMMDD` |
| `end_date` | | 생략하면 하루. 최대 366일 |

### `summarize_period_weather`
기간 내 자료를 서버에서 집계해 요약 통계만 반환합니다.

| 인자 | 필수 | 설명 |
|---|---|---|
| `location` | ✓ | 지역명, 지점번호, 또는 `"위도, 경도"` |
| `start_date` | ✓ | 분석 시작일 |
| `end_date` | ✓ | 분석 종료일 (최대 약 30년) |
| `base_temp_c` | | 적산온도 기준온도(°C) |
| `group_by` | | `none`(기본), `year`(연도별), `month`(연-월별, 최대 120개월), `month_of_year`(1\~12월별 여러 해 평균) |

`month_of_year`에서 강수량·일수 같은 합계 항목은 해당 월의 **연평균값**이고, `record_*` 항목은 기간 중 **극값과 발생일**입니다.

### `find_nearest_stations`
위경도(WGS84, 십진수 도)에서 가까운 관측소를 거리순으로 반환합니다.

| 인자 | 필수 | 설명 |
|---|---|---|
| `latitude` | ✓ | 위도 (예: `33.45`) |
| `longitude` | ✓ | 경도 (예: `126.56`) |
| `count` | | 반환할 관측소 수 (1\~20, 기본 3) |

거리는 직선거리입니다. 고도, 산맥, 해안 같은 지형 차이는 반영하지 않으므로, 거리가 비슷한 관측소가 여럿이면 조사지점과 환경이 더 비슷한 곳을 고르세요.

### `search_weather_stations`
지원하는 ASOS 지점을 검색합니다. `keyword`에 지점명, 지점번호, 시도(`"경북"`, `"경상북도"`), 권역(`"경상"`, `"수도권"`)을 넣을 수 있고, 비우면 전체 목록을 반환합니다.

### 질문 예시

- "2024년 8월 서울 폭염일수랑 열대야 일수 알려줘"
- "제주 2015\~2024년 연도별 강수량과 폭염일수 비교해줘" → `group_by="year"`
- "서귀포 1991\~2020년 월별 평년기온 구하고 2024년과 비교해줘" → `group_by="month_of_year"`
- "위도 33.30, 경도 126.57 근처 관측소로 올해 3\~6월 기준온도 10도 적산온도 계산해줘"
- "이 조사지점들 좌표마다 가장 가까운 관측소 찾아줘"

## 통계 정의와 한계

| 항목 | 기준 |
|---|---|
| 폭염일 | 일최고기온 33°C 이상 |
| 열대야 (근사) | 일최저기온 25°C 이상. 기상청 공식 정의(18:01\~익일 09:00 최저기온)와 다를 수 있습니다 |
| 영하일 | 일최저기온 0°C 미만 |
| 결빙일 | 일최고기온 0°C 미만 |
| 강수일 | 일강수량 0.1mm 이상 |
| 적설일 | 일 최심적설 0cm 초과 |
| 적산온도 | 일별 `max(0, (최고+최저)/2 − 기준온도)`의 합 |

- 날짜 기준은 한국시간(KST)입니다. 기상청 안내에 따르면 전날 자료는 당일 오전 10시 이후에 확인할 수 있으므로, 그 전에 어제 자료를 요청하면 비어 있을 수 있습니다.
- 지점마다 관측 시작 연도가 다르고, 이전·폐지된 지점도 있습니다. 결측일은 통계에서 빠지며 `missing_days`로 알려 줍니다.
- 긴 기간은 1년 단위로 나눠 요청하므로 30년 조회는 API 호출을 약 30번 씁니다. 공공데이터포털 개발계정은 하루 10,000번까지 호출할 수 있습니다.
- `month_of_year`로 만든 값은 관측값을 그대로 평균한 것입니다. 결측 처리 방식이 달라 기상청이 발표하는 공식 평년값과 조금 다를 수 있습니다.
- 내장 지점 목록은 현재 운영 중인 ASOS 95개 지점입니다. 좌표는 현재 관측소 위치이며 대관령(100)은 검증된 좌표가 없어 좌표 검색에서만 빠집니다. 같은 지점번호라도 과거에 위치가 옮겨졌을 수 있습니다.

## 개발

```bash
uv venv
uv pip install -e ".[dev]"
uv run python -m pytest -v
uv run python -m ruff check src tests
uv run python -m ruff format --check src tests
```

인증키로 실제 API를 확인하려면 (PowerShell은 `$env:KMA_API_KEY="..."`, macOS/Linux는 `export KMA_API_KEY="..."`로 먼저 설정):

```bash
uv run python -c "import asyncio; from kma_historical_mcp.server import summarize_period_weather as s; print(asyncio.run(s('제주', '2024-08-01', '2024-08-31')))"
```

테스트는 [respx](https://lundberg.github.io/respx/)로 API를 모킹하므로 인증키나 네트워크 없이 돌아갑니다. MCP Python SDK 1.22 이상(2.x 포함)에서 동작합니다.

## 보안

- 인증키는 `env`로만 넘기고 코드나 저장소에 넣지 마세요. `.env`와 `claude_desktop_config.json`은 `.gitignore`에 들어 있습니다.
- 서버는 오류 메시지와 로그에 인증키가 포함된 요청 URL을 남기지 않습니다.

## 데이터 출처

관측자료는 기상청이 공공데이터포털을 통해 제공하는 「기상청_지상(종관, ASOS) 일자료 조회서비스」에서 가져옵니다. 이 서버로 얻은 자료를 논문이나 보고서에 쓸 때는 출처를 기상청으로 밝혀 주세요.

## License

MIT (이 저장소의 코드에 적용됩니다. 기상 자료의 이용 조건은 공공데이터포털의 해당 API 안내를 따릅니다.)
