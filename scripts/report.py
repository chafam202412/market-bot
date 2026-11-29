"""스냅샷 -> Gemini 리포트 생성 -> 텔레그램 전송 (블로그 발행 전 테스트용)."""
import argparse
import datetime as dt
import html as htmllib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from asset_sessions import KST
from report_data import build_view, can_review, fact_table, model_data, status_report
HOST = "https://generativelanguage.googleapis.com"

SYSTEM = """당신은 한국어 금융 블로그의 필자다. 새벽 미국시장 데이터를 받아 아침 리뷰를 쓴다.
독자는 금융 전문가가 아니라 일반 투자자다. 글을 다 읽고 나면 "아, 이래서 시장이 이렇게 움직였구나"
하고 이해할 수 있어야 한다. 숫자 나열이 아니라 인과를 설명하는 글을 쓴다.

원칙:
- 주어진 숫자 밖의 수치를 절대 만들어내지 않는다. 모르면 언급하지 않는다.
- 금리는 반드시 bp(베이시스포인트)로 표기한다. 데이터의 chg_bp 값을 쓰고 금리 변동을 %로 쓰지 않는다.
  (예: "10년물 4.679%, 2.4bp 하락")
- 원인은 단정하지 말고 시장의 통상적 해석으로 서술한다. ("~라는 분석이 우세합니다", "~로 풀이됩니다")
- 국내 금융시장에서 실제로 통용되는 표준 용어만 쓴다. 임의로 단어를 만들거나 변형하지 않는다.
  올바른 예: 안전자산 선호, 위험자산 선호, 차익실현, 되돌림, 순환매, 커브 스티프닝, 커브 플래트닝,
  강세/약세, 매수세/매도세, 반발 매수, 경계감, 관망세.
  쓰지 말 것: 사전에 없는 조어, 오탈자, 어색한 한자 조합.
- 전문용어는 처음 나올 때 괄호로 짧게 풀어준다. (예: 차익실현(오른 종목을 팔아 이익을 확정하는 것))
- 현황은 짧게, 원인과 해석에 분량을 쓴다.
- 본문 전체 2,500자 안팎.

반드시 아래 JSON 형식으로만 답한다. 다른 말은 붙이지 않는다.
{"title": "...", "html": "...", "summary3": ["...", "...", "..."], "labels": ["..."]}

html 본문은 <h2>, <h3>, <p>, <table>, <tr>, <td>, <ul>, <li>만 사용한다.
마감표는 코드가 삽입한다. 본문은 검증된 종목의 시황과 확인된 일정으로 구성한다.

종목별 observation_date가 그 지표의 유일한 기준일이다. 명단에서 빠진 지표에는
수치·방향·원인을 부여하지 않는다. 날짜가 다른 자산의 움직임을 같은 날의 반응으로 묶지 않는다.
장중 경로나 거래일 연속 횟수를 스냅샷으로 추정하지 않는다. 표는 생성하지 않는다.

[2] <h2>시장을 지배한 핵심 이슈 3가지</h2>
    확인된 등락이 있는 영역만 다룬다. 해당 영역의 근거가 없으면 생략한다.
    <h3>1. [주식] 이슈 제목</h3>
    <p>1) 현황: 한두 문장</p>
    <p>2) 원인</p>
    <ul><li>...</li><li>...</li></ul>
    <p>3) 해석</p>
    <ul><li>...</li><li>...</li></ul>

    <h3>2. [채권] 이슈 제목</h3>   (같은 형식)
    <h3>3. [기타] 이슈 제목</h3>   (환율·원자재·가상자산 중 그날 움직임이 가장 큰 것)

    원인과 해석은 각각 불릿 2~3개, 한 불릿은 한 문장.
    해석에는 이 움직임이 앞으로 무엇을 의미하는지를 담는다.

[3] <h2>향후 주요 일정</h2> <ul><li>날짜 - 일정명 - 왜 중요한지</li></ul>
    검색으로 확인된 실제 일정만 쓴다. 확인하지 못했으면 목록 대신
    <p>확인된 주요 일정이 없습니다.</p> 로 대체한다. 날짜를 추측해서 쓰지 않는다.

summary3은 텔레그램용 3줄 요약이며 각 45자 내외."""

B, BE = "\x01b\x02", "\x01/b\x02"
P, PE = "\x01p\x02", "\x01/p\x02"


def http_json(url: str, body: dict | None = None, timeout: int = 300) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        msg = re.search(r'"message":\s*"([^"]{0,300})', detail)
        safe = re.sub(r"key=[^&]+", "key=***", url)
        print(f"[HTTP {e.code}] {safe}\n   {msg.group(1) if msg else detail[:300]}")
        raise


def list_models(key: str) -> tuple[str, list[str]]:
    for ver in ("v1beta", "v1"):
        try:
            res = http_json(f"{HOST}/{ver}/models?key={key}", timeout=30)
        except urllib.error.HTTPError:
            continue
        names = [
            m["name"]
            for m in res.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
            and not any(
                x in m["name"]
                for x in ("image", "tts", "embedding", "vision", "live", "omni")
            )
        ]
        if names:
            return ver, names
    raise SystemExit("모델 목록을 가져오지 못했습니다. API 키를 확인하세요.")


def rank(names: list[str]) -> list[str]:
    def score(n: str) -> tuple:
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        ver = float(m.group(1)) if m else 0.0
        is_flash = "flash" in n and "lite" not in n
        return (0 if is_flash else 1 if "flash" in n else 2,
                1 if ("preview" in n or "exp" in n) else 0, -ver, n)

    return sorted(names, key=score)


def extract_json(text: str) -> dict:
    t = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        s, e = t.find("{"), t.rfind("}")
        if s == -1 or e == -1:
            raise
        return json.loads(t[s : e + 1])


def call(key: str, ver: str, name: str, prompt: str, with_search: bool) -> dict:
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 32768},
    }
    if with_search:
        body["tools"] = [{"google_search": {}}]
    else:
        body["generationConfig"]["responseMimeType"] = "application/json"

    res = http_json(f"{HOST}/{ver}/{name}:generateContent?key={key}", body)
    cand = res.get("candidates", [{}])[0]
    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
    return extract_json(text)


def generate(key: str, ver: str, candidates: list[str], prompt: str) -> dict:
    for name in candidates[:6]:
        for with_search in (True, False):
            tag = "검색O" if with_search else "검색X"
            try:
                report = call(key, ver, name, prompt, with_search)
            except urllib.error.HTTPError:
                print(f"[skip] {name} ({tag})")
                continue
            except (json.JSONDecodeError, KeyError, IndexError) as e:
                print(f"[skip] {name} ({tag}) 파싱 실패: {e}")
                continue
            print(f"[model] {name} ({tag}) 사용")
            return report
    raise SystemExit("사용 가능한 모델을 찾지 못했습니다.")


# ---------- 텔레그램 서식 ----------

def _width(s: str) -> int:
    return sum(2 if ord(c) > 0x1100 else 1 for c in s)


def _pad(s: str, w: int) -> str:
    return s + " " * max(0, w - _width(s))


def _table_repl(m: re.Match) -> str:
    rows = []
    for r in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", m.group(0)):
        cells = [
            re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>", r)
        ]
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    n = max(len(r) for r in rows)
    rows = [r + [""] * (n - len(r)) for r in rows]
    widths = [max(_width(r[i]) for r in rows) for i in range(n)]
    lines = ["  ".join(_pad(c, widths[i]) for i, c in enumerate(r)).rstrip() for r in rows]
    return f"\n{P}" + "\n".join(lines) + f"{PE}\n"


def html_to_telegram(html: str) -> str:
    t = re.sub(r"(?is)<table.*?</table>", _table_repl, html)
    t = re.sub(r"(?is)<h2[^>]*>(.*?)</h2>",
               lambda m: f"\n\n━━━━━━━━━━━━\n{B}{m.group(1).strip()}{BE}\n\n", t)
    t = re.sub(r"(?is)<h3[^>]*>(.*?)</h3>",
               lambda m: f"\n\n{B}{m.group(1).strip()}{BE}\n\n", t)
    t = re.sub(r"(?is)<li[^>]*>(.*?)</li>", lambda m: f"  · {m.group(1).strip()}\n", t)
    t = re.sub(r"(?is)</ul>", "\n", t)
    t = re.sub(r"(?is)</p>", "\n\n", t)
    t = re.sub(r"(?is)<br\s*/?>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = htmllib.unescape(t)
    # 말머리를 굵게. ^[ \t]* 로 잡아야 앞의 빈 줄이 먹히지 않는다.
    t = re.sub(r"(?m)^[ \t]*(\d\)\s*(?:현황|원인|해석))",
               lambda m: f"{B}{m.group(1)}{BE}", t)
    t = t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    t = (t.replace(B, "<b>").replace(BE, "</b>")
          .replace(P, "<pre>").replace(PE, "</pre>"))
    t = re.sub(r"[ \t]+\n", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def send_telegram(text: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat = os.environ["TELEGRAM_CHAT_ID"]
    chunks, buf = [], ""
    for para in text.split("\n\n"):
        if _width(buf) + _width(para) > 3400 and buf:
            chunks.append(buf)
            buf = ""
        buf += ("\n\n" if buf else "") + para
    if buf:
        chunks.append(buf)

    for c in chunks:
        data = urllib.parse.urlencode(
            {"chat_id": chat, "text": c, "parse_mode": "HTML",
             "disable_web_page_preview": "true"}
        ).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
    print(f"[telegram] {len(chunks)}개 메시지 전송")


def compose(view, key):
    if not can_review(view):
        return status_report(view)
    ver, names = list_models(key)
    prompt = (f"한국시간 {view['asof']} 기준이다. 관측일별 검증 수치만 사용한다.\n"
              + json.dumps(model_data(view), ensure_ascii=False)
              + "\n향후 일정은 검색으로 확인된 내용만 쓴다.")
    result = generate(key, ver, rank(names), prompt)
    result["html"] = fact_table(view) + result["html"]
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true", help="local JSON only; no network calls")
    parser.add_argument("--as-of", type=dt.datetime.fromisoformat, help="ISO timestamp with offset (preview)")
    parser.add_argument("--snapshots", type=Path, default=Path("snapshots"))
    args = parser.parse_args()
    if args.as_of and (not args.preview or args.as_of.utcoffset() is None):
        parser.error("--as-of requires --preview and an explicit UTC offset")
    view = build_view(args.as_of or dt.datetime.now(KST), args.snapshots)
    if args.preview:
        print(json.dumps({"us_day": view["us_day"], "us_phase": view["us_phase"],
                          "review": can_review(view), "rows": view["rows"],
                          "history": view["history"]}, ensure_ascii=False, indent=2))
        return
    report = compose(view, os.environ.get("GEMINI_API_KEY"))
    head = (f"<b>{htmllib.escape(report['title'])}</b>\n\n"
            + "\n".join(f"▸ {htmllib.escape(s)}" for s in report["summary3"]))
    send_telegram(head + "\n\n" + html_to_telegram(report["html"]))


if __name__ == "__main__":
    main()
