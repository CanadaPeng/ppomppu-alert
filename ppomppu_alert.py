#!/usr/bin/env python3
"""뽐뿌 게시판 키워드 새 글 → 카카오톡 '나에게 보내기' 알림.

표준 라이브러리만 사용하므로 설치할 패키지가 없습니다.
GitHub Actions에서 실행되며, 상태(마지막으로 본 글 번호)와 카카오 토큰은
저장소의 Variables / Secrets에 보관합니다.

사용법:
  python3 ppomppu_alert.py setup   # 최초 1회: 인가 코드 → 토큰 발급 → 테스트 메시지
  python3 ppomppu_alert.py run     # 새 글 확인 및 알림 (10분마다 자동 실행)

환경변수(선택):
  PPOMPPU_BOARD      게시판 id (기본 ppomppu)
  PPOMPPU_PAGES      기본으로 읽는 목록 페이지 수 (기본 2)
  PPOMPPU_MAX_PAGES  마지막으로 본 글까지 거슬러 올라갈 최대 페이지 수 (기본 25)
  PPOMPPU_MAX_POSTS  한 번에 읽는 최대 글 수 (기본 500)
  NET_RETRIES        네트워크 요청 재시도 횟수 (기본 4)
  NET_TIMEOUT        요청 한 건의 타임아웃 초 (기본 20)
"""
import html
import http.cookiejar
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BOARD = os.environ.get("PPOMPPU_BOARD") or "ppomppu"
PAGES = max(1, int(os.environ.get("PPOMPPU_PAGES") or "2"))
MAX_PAGES = max(PAGES, int(os.environ.get("PPOMPPU_MAX_PAGES") or "25"))
MAX_POSTS = max(20, int(os.environ.get("PPOMPPU_MAX_POSTS") or "500"))
KEYWORDS = [k.strip() for k in (os.environ.get("KEYWORDS") or "두유").split(",") if k.strip()]
REDIRECT_URI = os.environ.get("KAKAO_REDIRECT_URI") or "http://localhost/oauth"
MAX_SEND = 10  # 한 번에 보내는 최대 알림 수

RETRIES = max(1, int(os.environ.get("NET_RETRIES") or "4"))
TIMEOUT = float(os.environ.get("NET_TIMEOUT") or "20")
BACKOFF_BASE = float(os.environ.get("NET_BACKOFF_BASE") or "1.5")
BACKOFF_MAX = 15.0
PAGE_DELAY = 0.4  # 목록 페이지를 연달아 읽을 때의 간격(초)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
FORM = "application/x-www-form-urlencoded;charset=utf-8"

ANCHOR = re.compile(r"<a\s[^>]*href=[\"']([^\"']*view\.php\?[^\"']*)[\"'][^>]*>(.*?)</a>", re.S | re.I)
TAG = re.compile(r"<[^>]+>")


class NetworkError(urllib.error.URLError):
    """재시도해도 해결되지 않은 네트워크 오류."""


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"오류: {name} 값이 없습니다. 저장소 Settings > Secrets and variables > Actions 를 확인하세요.")
    return value


def browser_headers(referer=None, accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"):
    headers = {
        "User-Agent": UA,
        "Accept": accept,
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if referer:
        headers["Referer"] = referer
    return headers


# 쿠키(pp_ck)가 없으면 뽐뿌가 목록 요청을 403으로 막는다. 쿠키를 받아 두는 opener를 공용으로 쓴다.
COOKIE_JAR = http.cookiejar.CookieJar()
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(COOKIE_JAR))


def _retry_delay(attempt, error):
    """재시도 대기 시간: 지수 백오프 + 약간의 흔들림. Retry-After 가 있으면 그 값을 따른다."""
    if isinstance(error, urllib.error.HTTPError):
        retry_after = error.headers.get("Retry-After") if error.headers else None
        if retry_after and retry_after.strip().isdigit():
            return min(BACKOFF_MAX, float(retry_after))
    delay = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** (attempt - 1)))
    return delay * (1 + random.uniform(0, 0.2))


def _is_transient(error):
    """잠시 뒤 다시 해 보면 풀릴 만한 오류인지."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500 or error.code in (408, 425, 429)
    return True  # 타임아웃·연결 실패·DNS·SSL 등


def http(url, data=None, headers=None, timeout=TIMEOUT, retries=RETRIES):
    """요청 한 건. 일시적 오류(타임아웃, URLError, HTTP 5xx/429)는 백오프를 두고 다시 시도한다."""
    retries = max(1, retries)
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=body, headers=headers or {})
        try:
            with OPENER.open(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if not _is_transient(e):
                raise
            if attempt >= retries:
                raise
            error, reason = e, f"HTTP {e.code}"
        except OSError as e:  # URLError, TimeoutError, 연결 끊김, SSL 오류 포함
            if attempt >= retries:
                raise NetworkError(f"네트워크 오류로 {retries}회 실패 ({type(e).__name__}: {e}) — {url}") from e
            error, reason = e, f"{type(e).__name__}: {e}"
        delay = _retry_delay(attempt, error)
        print(f"  [재시도 {attempt}/{retries - 1}] {url} — {reason} · {delay:.1f}초 뒤 다시 시도",
              file=sys.stderr)
        time.sleep(delay)


def warm_up(referer):
    """쿠키를 새로 받아 둔다(403이 났을 때 한 번)."""
    COOKIE_JAR.clear()
    req = urllib.request.Request(referer, headers=browser_headers(referer))
    try:
        with OPENER.open(req, timeout=TIMEOUT) as r:
            r.read(2048)  # 본문은 필요 없고 Set-Cookie 만 받으면 된다
    except OSError:
        pass


# ---------------------------------------------------------------- 뽐뿌 읽기
def board_url(no=None, mobile=False):
    if no is None:
        return f"https://www.ppomppu.co.kr/zboard/zboard.php?id={BOARD}"
    if mobile:
        return f"https://m.ppomppu.co.kr/new/bbs_view.php?id={BOARD}&no={no}"
    return f"https://www.ppomppu.co.kr/zboard/view.php?id={BOARD}&no={no}"


def list_url(page, mobile=False):
    if mobile:
        return f"https://m.ppomppu.co.kr/new/bbs_list.php?id={BOARD}&page={page}"
    return f"https://www.ppomppu.co.kr/zboard/zboard.php?id={BOARD}&page={page}"


TITLE_BLOCK = re.compile(r"<li[^>]*class=[\"'][^\"']*\btitle\b[^\"']*[\"'][^>]*>(.*?)</li>", re.S | re.I)
NOISE = re.compile(r"<span[^>]*class=[\"'][^\"']*\b(?:rp|cmt|comment|reply)\b[^\"']*[\"'][^>]*>.*?</span>",
                   re.S | re.I)


def clean_text(fragment):
    fragment = NOISE.sub(" ", fragment)  # 댓글 수 같은 덧붙은 표시는 뺀다
    return " ".join(html.unescape(TAG.sub(" ", fragment)).split())


def parse_posts(page_html):
    """목록 HTML에서 {글번호: 제목} 추출. 한 글에 링크가 여러 개면 가장 긴 텍스트를 제목으로.

    모바일 목록은 한 줄 전체(제목·시간·조회수·작성자)를 <a> 하나로 감싸므로, 안에 제목 칸이 있으면
    그 칸만 쓴다(알림 문구가 지저분해지지 않도록).
    """
    posts = {}
    for href, inner in ANCHOR.findall(page_html):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(html.unescape(href)).query)
        if query.get("id", [""])[0] != BOARD:
            continue
        no = query.get("no", [""])[0]
        if not no.isdigit():
            continue
        block = TITLE_BLOCK.search(inner)
        title = clean_text(block.group(1) if block else inner)
        if len(title) > len(posts.get(int(no), "")):
            posts[int(no)] = title
    return {n: t for n, t in posts.items() if t}


RSS_ITEM = re.compile(r"<item\b.*?</item>", re.S | re.I)
RSS_FIELD = r"<{0}\b[^>]*>(?:\s*<!\[CDATA\[)?(.*?)(?:\]\]>\s*)?</{0}>"


def decode(raw):
    """페이지에 적힌 charset/encoding 대로 디코딩 (없으면 EUC-KR)."""
    m = re.search(rb"(?:charset|encoding)\s*=\s*[\"']?([\w-]+)", raw[:2000], re.I)
    enc = m.group(1).decode().lower() if m else "cp949"
    enc = "cp949" if enc in ("euc-kr", "euckr", "ks_c_5601-1987") else enc
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("cp949", errors="replace")


def get_page(url, referer):
    headers = browser_headers(referer)
    try:
        return decode(http(url, headers=headers))
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            raise
        print(f"  접속 쿠키를 새로 받고 다시 시도합니다 (HTTP {e.code}).", file=sys.stderr)
        warm_up(referer)
        return decode(http(url, headers=headers))


def parse_rss(xml):
    posts = {}
    for item in RSS_ITEM.findall(xml):
        title = re.search(RSS_FIELD.format("title"), item, re.S | re.I)
        link = re.search(RSS_FIELD.format("link"), item, re.S | re.I)
        if not (title and link):
            continue
        no = urllib.parse.parse_qs(urllib.parse.urlparse(html.unescape(link.group(1).strip())).query).get("no", [""])[0]
        if no.isdigit():
            posts[int(no)] = clean_text(title.group(1))
    return {n: t for n, t in posts.items() if t}


def from_rss():
    return parse_rss(get_page(f"https://www.ppomppu.co.kr/rss.php?id={BOARD}", "https://www.ppomppu.co.kr/"))


def crawl(fetch_page, last, name):
    """목록을 1페이지부터 넘겨 가며 last(마지막으로 본 글 번호)까지 거슬러 올라간다.

    RSS 는 최근 15개만 주므로, 그 사이 글이 많이 올라오면 예전 코드는 그 글들을 아예 보지 못했다.
    목록 페이지는 번호가 큰 순서로 내려가므로, 한 페이지의 가장 큰 번호가 last 이하가 되면
    그 아래는 이미 본 글뿐이다. 무한 반복을 막으려고 페이지 수·글 수 상한을 둔다.

    반환: (posts, complete) — complete 는 last 까지 닿았는지 여부.
    """
    posts = {}
    complete = last is None  # 첫 실행이면 거슬러 올라갈 기준이 없다
    limit = MAX_PAGES if last is not None else PAGES
    prev_max = None
    for page in range(1, limit + 1):
        if page > 1:
            time.sleep(PAGE_DELAY)
        page_posts = parse_posts(fetch_page(page))
        if not page_posts:
            print(f"  [{name}] {page}페이지에 글이 없어 여기서 멈춥니다.", file=sys.stderr)
            complete = True
            break
        posts.update(page_posts)
        page_max = max(page_posts)

        if prev_max is not None and page_max >= prev_max:
            # 페이지 번호가 먹히지 않아 같은 목록이 반복되는 경우
            print(f"  [{name}] {page}페이지가 앞 페이지와 같습니다. 페이지 이동이 되지 않아 멈춥니다.",
                  file=sys.stderr)
            break
        prev_max = page_max

        if last is not None and page_max <= last:
            complete = True  # 이 페이지까지 왔으면 last 는 이미 지나왔다
            break
        if page >= PAGES and len(posts) >= MAX_POSTS:
            print(f"  [{name}] 한 번에 읽는 글 수 상한({MAX_POSTS}개)에 닿아 멈춥니다.", file=sys.stderr)
            break
    else:
        if last is not None:
            print(f"  [{name}] 페이지 상한({limit}페이지)에 닿아 멈춥니다.", file=sys.stderr)

    if last is not None and not complete:
        print(f"  주의: 마지막으로 본 글({last})까지 닿지 못했습니다. 그보다 오래된 글 일부는 확인하지 못했을 수 있습니다.",
              file=sys.stderr)
    return posts, complete


def fetch_posts(last=None):
    """모바일 목록 → PC 목록 → RSS 순서로 시도해서 처음 성공한 결과를 사용."""
    errors = []
    for name, fetch_page in (
        ("모바일 목록", lambda page: get_page(list_url(page, mobile=True), "https://m.ppomppu.co.kr/")),
        ("PC 목록", lambda page: get_page(list_url(page), "https://www.ppomppu.co.kr/")),
    ):
        try:
            posts, complete = crawl(fetch_page, last, name)
        except urllib.error.HTTPError as e:
            errors.append(f"{name}: HTTP {e.code}")
            continue
        except Exception as e:  # 네트워크 오류 등
            errors.append(f"{name}: {type(e).__name__} {e}")
            continue
        if posts:
            print(f"[{name}]에서 글 {len(posts)}개를 읽었습니다." + (f" (실패: {', '.join(errors)})" if errors else ""))
            return posts, complete
        errors.append(f"{name}: 글을 찾지 못함")

    try:  # 마지막 수단. 최근 15개만 오므로 그보다 오래된 글은 놓칠 수 있다.
        posts = from_rss()
        if posts:
            print(f"[RSS]에서 글 {len(posts)}개를 읽었습니다. (RSS는 최근 15개만 제공해 그 사이 글이 많으면 일부를 "
                  f"건너뛸 수 있습니다. 실패: {', '.join(errors)})", file=sys.stderr)
            return posts, False
        errors.append("RSS: 글을 찾지 못함")
    except Exception as e:
        errors.append(f"RSS: {type(e).__name__} {e}")

    sys.exit("오류: 뽐뿌 글 목록을 읽지 못했습니다. " + " / ".join(errors))


def matched_keyword(title):
    flat = title.replace(" ", "").lower()
    for kw in KEYWORDS:
        if kw.replace(" ", "").lower() in flat:
            return kw
    return None


# ---------------------------------------------------------------- 카카오
def kakao_token(params):
    params = {**params, "client_id": env("KAKAO_REST_API_KEY")}
    secret = os.environ.get("KAKAO_CLIENT_SECRET", "").strip()
    if secret:
        params["client_secret"] = secret
    try:
        return json.loads(http("https://kauth.kakao.com/oauth/token", params, {"Content-Type": FORM}))
    except urllib.error.HTTPError as e:
        sys.exit(f"오류: 카카오 토큰 요청 실패 (HTTP {e.code}) {e.read().decode(errors='replace')}")
    except NetworkError as e:
        sys.exit(f"오류: 카카오 토큰 요청 실패 — {e}")


def save_refresh_token(token):
    gh_set("secret", "KAKAO_REFRESH_TOKEN", token)
    print("카카오 리프레시 토큰을 Secrets에 저장했습니다.")


def get_access_token():
    tok = kakao_token({"grant_type": "refresh_token", "refresh_token": env("KAKAO_REFRESH_TOKEN")})
    if tok.get("refresh_token"):  # 만료 1개월 미만일 때만 새로 내려옴
        save_refresh_token(tok["refresh_token"])
    return tok["access_token"]


def send_kakao(access_token, text, url, mobile_url=None, button="글 보기"):
    template = {
        "object_type": "text",
        "text": text[:200],
        "link": {"web_url": url, "mobile_web_url": mobile_url or url},
        "button_title": button,
    }
    try:
        res = json.loads(http(
            "https://kapi.kakao.com/v2/api/talk/memo/default/send",
            {"template_object": json.dumps(template, ensure_ascii=False)},
            {"Authorization": f"Bearer {access_token}", "Content-Type": FORM},
        ))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"카톡 발송 실패 (HTTP {e.code}) {e.read().decode(errors='replace')}")
    if res.get("result_code") != 0:
        raise RuntimeError(f"카톡 발송 실패: {res}")


# ---------------------------------------------------------------- GitHub 저장소 설정 쓰기
def gh_set(kind, name, value):
    env("GH_TOKEN")
    cmd = ["gh", kind, "set", name, "--repo", env("GITHUB_REPOSITORY")]
    if kind == "variable":
        subprocess.run(cmd + ["--body", value], check=True)
    else:  # secret 은 명령줄에 노출되지 않도록 표준입력으로 전달
        subprocess.run(cmd, input=value.encode(), check=True)


# ---------------------------------------------------------------- 실행 모드
def setup():
    code = env("KAKAO_AUTH_CODE")
    if "code=" in code:  # 주소 전체를 붙여넣은 경우
        code = urllib.parse.parse_qs(urllib.parse.urlparse(code).query).get("code", [""])[0]
    tok = kakao_token({"grant_type": "authorization_code", "redirect_uri": REDIRECT_URI, "code": code})
    save_refresh_token(tok["refresh_token"])
    send_kakao(tok["access_token"], "✅ 뽐뿌 알림 봇이 카카오톡에 연결됐습니다.", board_url())
    print("테스트 메시지를 보냈습니다. 카카오톡 '나와의 채팅'을 확인하세요.")


def run():
    raw_last = os.environ.get("LAST_SEEN_NO", "").strip()
    last = int(raw_last) if raw_last.isdigit() else None

    posts, complete = fetch_posts(last)
    newest = sorted(posts, reverse=True)
    print(f"뽐뿌 목록에서 글 {len(posts)}개를 읽었습니다"
          + (f" (마지막으로 본 글 {last}까지 확인)" if last is not None and complete else "")
          + ". 최신 글 5개:")
    for n in newest[:5]:
        print(f"  {n}  {posts[n]}")
    print(f"감시 키워드: {', '.join(KEYWORDS)}")

    if os.environ.get("DRY_RUN"):
        hits = [n for n in newest if (last is None or n > last) and matched_keyword(posts[n])]
        print(f"[테스트 모드] 읽은 글 중 키워드가 들어간 글 {len(hits)}개:")
        for n in hits:
            print(f"  {n}  {posts[n]}")
        print("[테스트 모드] 카톡 발송과 상태 저장은 하지 않았습니다.")
        return

    if last is None:  # 첫 실행: 기준점만 잡고 시작 알림
        access = get_access_token()
        send_kakao(access, f"🔔 뽐뿌 키워드 알림을 시작합니다.\n키워드: {', '.join(KEYWORDS)}\n"
                           f"지금부터 새로 올라오는 글을 알려드립니다.", board_url())
        gh_set("variable", "LAST_SEEN_NO", str(newest[0]))
        print(f"첫 실행: 기준 글 번호를 {newest[0]}로 저장했습니다.")
        return

    hits = sorted(n for n in posts if n > last and matched_keyword(posts[n]))
    batch = hits[:MAX_SEND]
    remaining = hits[MAX_SEND:]
    print(f"마지막으로 본 글 번호 {last} 이후 키워드 새 글: {len(hits)}개 (이번에 {len(batch)}개 발송)")

    access = get_access_token() if (batch or os.environ.get("DAILY")) else None
    for n in batch:
        kw = matched_keyword(posts[n])
        try:
            send_kakao(access, f"🛒 뽐뿌 '{kw}' 새 글\n{posts[n]}", board_url(n), board_url(n, mobile=True))
            print(f"  발송: {n} {posts[n]}")
        except RuntimeError as e:
            # 이 글은 못 보냈으니 이 앞까지만 진행: 다음 실행에서 이 글부터 다시 시도한다
            gh_set("variable", "LAST_SEEN_NO", str(max(last, n - 1)))
            print(f"  실패: {n} {posts[n]} — {e}", file=sys.stderr)
            raise

    if remaining:
        mark = remaining[0] - 1  # 못 보낸 글이 다음 실행에서 다시 잡히도록 그 앞에서 멈춘다
        print(f"한 번에 보내는 {MAX_SEND}개를 넘어 남은 {len(remaining)}개는 다음 실행에서 보냅니다.")
    else:
        mark = max(posts)
    if mark > last:
        gh_set("variable", "LAST_SEEN_NO", str(mark))
        print(f"마지막으로 본 글 번호를 {mark}로 저장했습니다.")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    {"setup": setup, "run": run}.get(mode, run)()
