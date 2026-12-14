"""
SMS 인증번호 전달 서버
iPhone 단축어에서 웹훅을 받아 Telegram/WeCom으로 전달합니다.
"""

import base64
import collections
import hashlib
import hmac
import logging
import os
import re
import struct
import time
from datetime import datetime, timezone, timedelta

import httpx
from Crypto.Cipher import AES
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

load_dotenv()

# ── 타임존 ──────────────────────────────────────────────────────────────────
KST = timezone(timedelta(hours=9))

# ── 로거 ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# 비밀값이 로그에 남지 않게 (2026-12-14)
# - httpx/httpcore INFO 로그는 요청 URL 전체를 찍어 WeCom corpsecret·access_token 이 남는다 → WARNING 이상만.
# - uvicorn 접근 로그는 /codes?k=<CODES_KEY> 를 그대로 찍는다 → 쿼리 값을 가린다.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_SECRET_QUERY_RE = re.compile(r"([?&](?:k|key|token|access_token|corpsecret)=)[^&\s\"]*", re.IGNORECASE)


def redact_secrets(text: str) -> str:
    return _SECRET_QUERY_RE.sub(r"\1***", text)


class _RedactAccessLog(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(redact_secrets(a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactAccessLog())

# ── 환경변수 ─────────────────────────────────────────────────────────────────
AUTH_TOKEN: str = os.environ.get("AUTH_TOKEN", "")
# /codes 조회 키. 비어 있으면 페이지를 아예 열지 않는다(무인증 공개 방지, 2026-11-11).
CODES_KEY: str = os.environ.get("CODES_KEY", "")
TELEGRAM_ENABLED: bool = os.environ.get("TELEGRAM_ENABLED", "false").lower() == "true"
TELEGRAM_BOT_TOKEN: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID: str = os.environ.get("TELEGRAM_CHAT_ID", "")
WECOM_ENABLED: bool = os.environ.get("WECOM_ENABLED", "false").lower() == "true"
WECOM_CORP_ID: str = os.environ.get("WECOM_CORP_ID", "")
WECOM_AGENT_ID: str = os.environ.get("WECOM_AGENT_ID", "")
WECOM_SECRET: str = os.environ.get("WECOM_SECRET", "")
WECOM_TO_USER: str = os.environ.get("WECOM_TO_USER", "")
WECOM_TOKEN: str = os.environ.get("WECOM_TOKEN", "")
WECOM_ENCODING_AES_KEY: str = os.environ.get("WECOM_ENCODING_AES_KEY", "")

_raw_senders = os.environ.get("ALLOWED_SENDERS", "").strip()
ALLOWED_SENDERS: list[str] = [s.strip() for s in _raw_senders.split(",") if s.strip()] if _raw_senders else []
# 텔레그램으로만 전달할 발신 태그(쉼표 구분). 예: "CN-6s"
_raw_tg_only = os.environ.get("TELEGRAM_ONLY_SENDERS", "").strip()
TELEGRAM_ONLY_SENDERS: list[str] = [s.strip() for s in _raw_tg_only.split(",") if s.strip()] if _raw_tg_only else []

# ── 정산 담당 봇용 인증번호 꺼내기 (2026-12-14) ─────────────────────────────
# 미니PC 정산 수집 봇이 부성·글로벌 로그인 때 받은 문자 인증번호를 가져간다.
# 키가 비어 있으면 /otp 자체가 없다(404). 키가 새도 아래 사이트 패턴에 맞는 문자만,
# 그것도 최근 OTP_MAX_AGE초 안의 것만 나간다 — 다른 사이트 인증번호는 절대 나가지 않는다.
OTP_PULL_KEY: str = os.environ.get("OTP_PULL_KEY", "")
OTP_MAX_AGE: int = int(os.environ.get("OTP_MAX_AGE", "300"))


def _parse_site_patterns(raw: str) -> dict[str, str]:
    # 형식: "bsmobile=부성|bsmobile;gntel=글로벌|gntel"
    out: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" not in part:
            continue
        name, pattern = part.split("=", 1)
        name, pattern = name.strip(), pattern.strip()
        if name and pattern:
            out[name] = pattern
    return out


OTP_SITE_PATTERNS: dict[str, str] = _parse_site_patterns(os.environ.get("OTP_SITE_PATTERNS", ""))


def kr_local_number(number: str) -> str:
    """발신번호를 숫자만 남기고 +82/82 국가번호를 0으로 바꾼다(예: +82 2-1234-5678 → 0212345678)."""
    d = re.sub(r"[^0-9]", "", number)
    if d.startswith("82") and len(d) >= 10:
        d = "0" + d[2:]
    return d


def _parse_site_senders(raw: str) -> dict[str, set[str]]:
    # 형식: "bsmobile=021234567,0327194434;gntel=0327194434" — 번호는 아무 형식이나 넣어도 숫자만 비교
    out: dict[str, set[str]] = {}
    for part in raw.split(";"):
        if "=" not in part:
            continue
        name, nums = part.split("=", 1)
        name = name.strip()
        found = {kr_local_number(n) for n in nums.split(",") if re.sub(r"[^0-9]", "", n)}
        if name and found:
            out[name] = found
    return out


# 사이트별 발신번호. 있으면 본문 패턴보다 우선한다(문자 본문엔 사이트 이름이 없음, 2026-12-14).
OTP_SITE_SENDERS: dict[str, set[str]] = _parse_site_senders(os.environ.get("OTP_SITE_SENDERS", ""))
OTP_BODY_PATTERN = r"인증코드"
# 정산 전용 발신번호(부성·글로벌 등). 이 번호의 문자는 직원 조회 페이지·WeCom 에 내보내지 않고
# 정산 봇(/otp)만 가져간다 — 개통 직원은 볼 필요가 없음(2026-12-14 사용자 결정).
SETTLEMENT_ONLY_SENDERS: set[str] = set().union(*OTP_SITE_SENDERS.values()) if OTP_SITE_SENDERS else set()


def is_settlement_only(sender: str) -> bool:
    return bool(SETTLEMENT_ONLY_SENDERS) and kr_local_number(sender) in SETTLEMENT_ONLY_SENDERS
_otp_hits: collections.deque = collections.deque(maxlen=200)
OTP_RATE_PER_MIN = 30

# ── 인증번호 추출 패턴 ───────────────────────────────────────────────────────
PATTERNS: list[str] = [
    r"인증번호[^\d]*(\d{4,8})",
    r"인증코드[^\d]*(\d{4,8})",
    r"확인코드[^\d]*(\d{4,8})",
    r"본인확인[^\d]*(\d{4,8})",
    r"verification\s*code[^\d]*(\d{4,8})",
    # 중국어 문자 (2026-09-14 추가 — 중국번호 아이폰 6s에서 알리바바 등 인증문자 전달용)
    # 예: 【阿里云】验证码123456，您正在… / 校验码：8765 / 动态码 4321
    r"[验驗]证码[^\d]*(\d{4,8})",
    r"校验码[^\d]*(\d{4,8})",
    r"动态码[^\d]*(\d{4,8})",
    r"(?:^|[^0-9])(\d{6})(?:[^0-9]|$)",  # 6자리 독립 숫자 (마지막 수단)
]

# ── 인증번호 히스토리 (최근 20개) ────────────────────────────────────────────
code_history: collections.deque = collections.deque(maxlen=20)

# ── FastAPI ─────────────────────────────────────────────────────────────────
app = FastAPI(title="SMS 인증번호 전달 서버", docs_url=None, redoc_url=None, openapi_url=None)


# ── 모델 ─────────────────────────────────────────────────────────────────────
class WebhookRequest(BaseModel):
    sender: str
    message: str
    token: str


# ── 헬퍼 함수 ────────────────────────────────────────────────────────────────

def normalize_phone(number: str) -> str:
    """비교를 위해 전화번호에서 숫자 외 문자를 제거합니다."""
    return re.sub(r"[^0-9]", "", number)


def is_allowed_sender(sender: str, allowed: list[str]) -> bool:
    """발신번호가 허용 목록에 있는지 확인합니다. 목록이 비어있으면 모두 허용."""
    if not allowed:
        return True
    normalized = normalize_phone(sender)
    return any(
        normalize_phone(a) in normalized or normalized in normalize_phone(a)
        for a in allowed
    )


def extract_code(text: str) -> str | None:
    """메시지에서 인증번호를 추출합니다."""
    for pattern in PATTERNS:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def format_message(sender: str, code: str, text: str, dt: datetime) -> str:
    snippet = text.strip()
    if len(snippet) > 80:
        snippet = snippet[:77] + "..."
    time_str = dt.strftime("%Y-%m-%d %H:%M:%S")
    return (
        "🔐 인증번호 감지\n"
        f"발신: {sender}\n"
        f"코드: {code}\n"
        f"원문: {snippet}\n"
        f"시각: {time_str}"
    )


async def send_telegram(message: str) -> bool:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload)
        if resp.status_code == 200:
            logger.info("Telegram 전송 성공")
            return True
        else:
            logger.error("Telegram 전송 실패: %s %s", resp.status_code, resp.text)
            return False
    except httpx.HTTPError as e:
        logger.error("Telegram 전송 오류: %s", e)
        return False


def _wecom_decrypt_echostr(encrypted: str, encoding_aes_key: str) -> str:
    key = base64.b64decode(encoding_aes_key + "=")
    cipher = AES.new(key, AES.MODE_CBC, key[:16])
    decrypted = cipher.decrypt(base64.b64decode(encrypted))
    pad = decrypted[-1]
    decrypted = decrypted[:-pad]
    msg_len = struct.unpack(">I", decrypted[16:20])[0]
    return decrypted[20:20 + msg_len].decode("utf-8")


def _wecom_verify_signature(token: str, timestamp: str, nonce: str, echostr: str, msg_signature: str) -> bool:
    items = sorted([token, timestamp, nonce, echostr])
    signature = hashlib.sha1("".join(items).encode()).hexdigest()
    return signature == msg_signature


async def get_wecom_access_token(client: httpx.AsyncClient) -> str | None:
    url = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
    params = {"corpid": WECOM_CORP_ID, "corpsecret": WECOM_SECRET}
    try:
        resp = await client.get(url, params=params)
        data = resp.json()
        if data.get("errcode") == 0:
            return data["access_token"]
        logger.error("WeCom 토큰 발급 실패: %s", data)
        return None
    except httpx.HTTPError as e:
        logger.error("WeCom 토큰 요청 오류: %s", e)
        return None


async def send_wecom(message: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            token = await get_wecom_access_token(client)
            if not token:
                return False
            url = f"https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token={token}"
            payload = {
                "touser": WECOM_TO_USER,
                "msgtype": "text",
                "agentid": int(WECOM_AGENT_ID),
                "text": {"content": message},
            }
            resp = await client.post(url, json=payload)
            data = resp.json()
            if data.get("errcode") == 0:
                logger.info("WeCom 전송 성공")
                return True
            logger.error("WeCom 전송 실패: %s", data)
            return False
    except httpx.HTTPError as e:
        logger.error("WeCom 전송 오류: %s", e)
        return False


# ── 엔드포인트 ────────────────────────────────────────────────────────────────

@app.get("/wecom/callback")
async def wecom_callback_verify(
    msg_signature: str,
    timestamp: str,
    nonce: str,
    echostr: str,
):
    if not _wecom_verify_signature(WECOM_TOKEN, timestamp, nonce, echostr, msg_signature):
        raise HTTPException(status_code=403, detail="서명 검증 실패")
    plaintext = _wecom_decrypt_echostr(echostr, WECOM_ENCODING_AES_KEY)
    logger.info("WeCom 콜백 검증 성공")
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(plaintext)


@app.get("/codes", response_class=HTMLResponse)
async def codes_page(k: str = ""):
    # 키가 없거나 틀리면 존재 자체를 숨긴다(404).
    if not CODES_KEY or not hmac.compare_digest(k.encode(), CODES_KEY.encode()):
        raise HTTPException(status_code=404, detail="Not Found")
    today = datetime.now(tz=KST).strftime("%Y-%m-%d")
    items_html = ""
    for entry in code_history:
        if not entry["time"].startswith(today):
            continue
        if is_settlement_only(entry["sender"]):
            continue  # 정산 전용(부성·글로벌) — 직원 화면에 표시하지 않음
        sender = entry['sender']
        if len(sender) >= 4:
            sender = sender[:3] + "****" + sender[-4:]
        items_html += f"""
        <div class="card">
            <div class="code">{entry['code']}</div>
            <div class="meta">발신: {sender}</div>
            <div class="meta">{entry['message']}</div>
            <div class="time">{entry['time']}</div>
        </div>"""
    if not items_html:
        items_html = '<div class="empty">수신된 인증번호가 없습니다.</div>'

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="referrer" content="no-referrer">
<title>인증번호</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, sans-serif; background: #f5f5f5; padding: 16px; }}
  h1 {{ font-size: 18px; color: #333; margin-bottom: 16px; text-align: center; }}
  .card {{ background: #fff; border-radius: 12px; padding: 16px; margin-bottom: 12px; box-shadow: 0 1px 4px rgba(0,0,0,0.1); }}
  .code {{ font-size: 36px; font-weight: bold; color: #1677ff; letter-spacing: 4px; text-align: center; margin-bottom: 8px; }}
  .meta {{ font-size: 13px; color: #666; margin-top: 4px; }}
  .time {{ font-size: 12px; color: #999; margin-top: 6px; }}
  .empty {{ text-align: center; color: #999; margin-top: 40px; }}
  .refresh-btn {{ display: block; width: 100%; padding: 12px; background: #1677ff; color: #fff; border: none; border-radius: 8px; font-size: 15px; cursor: pointer; margin-top: 8px; }}
</style>
</head>
<body>
<h1>🔐 인증번호</h1>
<button class="refresh-btn" onclick="location.reload()">새로고침</button>
{items_html}
</body>
</html>"""


@app.get("/otp")
async def otp_pull(request: Request, site: str = "", since: float = 0):
    # 키가 없거나 틀리면 존재 자체를 숨긴다(404). 키는 헤더로만 받는다(URL·접속 로그에 남지 않게).
    key = request.headers.get("x-otp-key", "")
    if not OTP_PULL_KEY or not hmac.compare_digest(key.encode(), OTP_PULL_KEY.encode()):
        raise HTTPException(status_code=404, detail="Not Found")
    now = time.time()
    while _otp_hits and now - _otp_hits[0] > 60:
        _otp_hits.popleft()
    if len(_otp_hits) >= OTP_RATE_PER_MIN:
        raise HTTPException(status_code=429, detail="Too Many Requests")
    _otp_hits.append(now)
    senders = OTP_SITE_SENDERS.get(site)
    pattern = OTP_SITE_PATTERNS.get(site)
    if not senders and not pattern:
        raise HTTPException(status_code=404, detail="Not Found")
    for entry in code_history:  # 최신순
        ts = entry.get("ts")
        if ts is None or entry.get("otp_taken"):
            continue
        if ts < since or now - ts > OTP_MAX_AGE:
            continue
        if senders:
            # 발신번호로 사이트를 가린다. 본문은 인증코드 문자인지만 본다.
            if kr_local_number(entry["sender"]) not in senders or not re.search(OTP_BODY_PATTERN, entry["message"]):
                continue
        elif not re.search(pattern, f"{entry['sender']} {entry['message']}", re.IGNORECASE):
            continue
        entry["otp_taken"] = True  # 같은 번호를 두 번 내주지 않는다
        logger.info("OTP 전달 | 사이트: %s", site)
        return {"code": entry["code"], "ts": ts}
    from fastapi.responses import Response
    return Response(status_code=204)


@app.get("/")
async def root():
    return {"status": "정상", "message": "SMS 인증번호 전달 서버가 실행 중입니다."}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "telegram": "활성화" if TELEGRAM_ENABLED else "비활성화",
        "wecom": "활성화" if WECOM_ENABLED else "비활성화",
    }


@app.post("/webhook")
async def webhook(body: WebhookRequest):
    # 인증 토큰 확인 (본문은 인증 전·후 모두 로그에 남기지 않는다 — 인증번호가 들어 있음)
    if not AUTH_TOKEN:
        logger.error("AUTH_TOKEN이 설정되지 않았습니다.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="서버 설정 오류: AUTH_TOKEN이 없습니다.",
        )
    if not hmac.compare_digest(body.token.encode(), AUTH_TOKEN.encode()):
        logger.warning("인증 실패")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증 토큰이 올바르지 않습니다.",
        )

    # 발신번호 필터
    if not is_allowed_sender(body.sender, ALLOWED_SENDERS):
        logger.info("발신번호 필터링 | 발신: %s", body.sender)
        return {"status": "filtered", "message": "허용되지 않은 발신번호입니다."}

    # 인증번호 추출
    code = extract_code(body.message)
    if not code:
        logger.info("인증번호 없음 | 발신: %s | 길이: %d", body.sender, len(body.message))
        return {"status": "skipped", "message": "인증번호를 찾을 수 없습니다."}

    now_kst = datetime.now(tz=KST)
    formatted = format_message(body.sender, code, body.message, now_kst)
    logger.info("인증번호 감지 | 발신: %s | 코드 길이: %d", body.sender, len(code))

    # 경로 분리(2026-09-14): TELEGRAM_ONLY_SENDERS 에 든 발신 태그(예: 중국번호 6s 의 "CN-6s")는
    # 텔레그램으로만 보내고 직원 조회 페이지(/codes)·WeCom 에는 남기지 않는다.
    # 그 외(한국 폰)는 종전대로 조회 페이지·WeCom 만 — 사장님 텔레그램으로는 보내지 않는다.
    # 목록이 비어 있으면 옛 동작(전부에게 전부) 유지.
    telegram_only = bool(TELEGRAM_ONLY_SENDERS) and body.sender.strip() in TELEGRAM_ONLY_SENDERS
    results: dict[str, str] = {}

    if telegram_only:
        if TELEGRAM_ENABLED:
            ok = await send_telegram(formatted)
            results["telegram"] = "성공" if ok else "실패"
        else:
            results["telegram"] = "비활성화"
        results["wecom"] = "건너뜀(텔레그램 전용 발신)"
        logger.info("전달 결과 | %s", results)
        return {"status": "forwarded", "code": code, "results": results}

    code_history.appendleft({
        "code": code,
        "sender": body.sender,
        "message": body.message.strip()[:100],
        "time": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
        "ts": time.time(),
    })

    if TELEGRAM_ENABLED and not TELEGRAM_ONLY_SENDERS:
        ok = await send_telegram(formatted)
        results["telegram"] = "성공" if ok else "실패"
    else:
        results["telegram"] = "비활성화" if not TELEGRAM_ENABLED else "건너뜀(텔레그램 전용 발신 아님)"

    if is_settlement_only(body.sender):
        results["wecom"] = "건너뜀(정산 전용 발신)"
    elif WECOM_ENABLED:
        ok = await send_wecom(formatted)
        results["wecom"] = "성공" if ok else "실패"
    else:
        results["wecom"] = "비활성화"

    logger.info("전달 결과 | %s", results)
    return {"status": "forwarded", "code": code, "results": results}
