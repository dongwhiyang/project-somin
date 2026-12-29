"""
프로젝트 소민 — 5단계 에이전틱 블로그 파이프라인
1) 주제 선정 (NVIDIA NIM 오픈 모델) — app.py에서 처리
2) 공공 API 수집 + NVIDIA NIM 초안
3) NVIDIA NIM 기술적 비판
4) NVIDIA NIM 재수정 (결자해지)
5) NVIDIA NIM 문체 튜닝 + SEO + 이미지 생성

모든 LLM/이미지 호출은 NVIDIA_API_KEY 하나로 NVIDIA NIM 오픈 무료 모델을 사용합니다.
  - 텍스트(주제·초안·비판·수정·SEO): LiteLLM 경유 OpenAI 호환
    `https://integrate.api.nvidia.com/v1` — NVIDIA_TEXT_MODELS 폴백 체인
  - 삽화 생성: Cloudflare Workers AI REST 1순위 (무료·카드 불필요)
    `https://api.cloudflare.com/client/v4/accounts/{id}/ai/run/@cf/black-forest-labs/flux-1-schnell`
    (CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN 미설정·실패 시 NVIDIA Visual GenAI NIM 폴백:
     `https://ai.api.nvidia.com/v1/genai/black-forest-labs/...` FLUX.2 Klein 등)

(함수명에 남아 있는 deepseek / qwen / mistral / nvidia / llama 는
 기존 호출부와의 호환을 위해 유지한 이름이며, 실제 호출은 모두 NVIDIA NIM입니다.)
"""
import os
import re
import json
import io
import time
import shutil
import base64
import hashlib
import subprocess
import requests
from litellm import completion
from docx import Document
from docx.shared import Pt
from docx.enum.text import WD_ALIGN_PARAGRAPH
from dotenv import load_dotenv

load_dotenv(override=True)

NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "")
NVIDIA_API_BASE = "https://integrate.api.nvidia.com/v1"
KCSC_API_KEY = os.getenv("KCSC_API_KEY", "")
LAW_API_KEY = os.getenv("LAW_API_KEY", "")
DATA_GO_KR_API_KEY = os.getenv("DATA_GO_KR_API_KEY", "")

# NVIDIA NIM 무료(Free Endpoint) 텍스트 모델 — 위에서부터 시도하고 실패(404/410/429/5xx/타임아웃/빈 응답 등)하면
# 다음 모델로 자동 폴백합니다.
# 2026-12-29 정리 (근거: 실행 로그 52262432989·52379289988·52205216744 등 + https://integrate.api.nvidia.com/v1/models):
#   - nvidia/nemotron-3-ultra-550b-a55b, google/gemma-3-12b-it → 매 호출 404 (제공 종료) → 제거
#   - qwen/qwen4-35b-a3b → 최근 모든 성공 실행에서 쓰인 검증 모델 (1순위)
#   - z-ai/glm-5.3-flash, moonshotai/kimi-k3.1-pro → 404는 아니지만 사고(reasoning) 토큰 폭주로
#     빈 응답·타임아웃이 잦음 → 사고 억제(enable_thinking=false) + 재시도로 보완
#   - minimaxai/minimax-m3.1-flash, nvidia/nemotron-3.5-lightning-30b-a3b → 2026-12-29 /v1/models 목록과
#     NVIDIA 모델 페이지(Free Endpoint: Available)에서 확인한 예비 후보 (죽은 모델이면 즉시 건너뜀)
NVIDIA_TEXT_MODELS = [
    "qwen/qwen4-35b-a3b",
    "z-ai/glm-5.3-flash",
    "minimaxai/minimax-m3.1-flash",
    "moonshotai/kimi-k3.1-pro",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
]

# NVIDIA NIM 호출 방어 설정 — 환경변수로 조정 가능
NVIDIA_REQUEST_TIMEOUT = float(os.getenv("NVIDIA_REQUEST_TIMEOUT", "150"))    # 1순위 모델 요청 타임아웃(초)
NVIDIA_FALLBACK_TIMEOUT = float(os.getenv("NVIDIA_FALLBACK_TIMEOUT", "90"))  # 폴백 모델 요청 타임아웃(초)
NVIDIA_MAX_ATTEMPTS = max(1, int(os.getenv("NVIDIA_MAX_ATTEMPTS", "2")))     # 모델당 최대 시도 횟수
NVIDIA_RETRY_BACKOFF = float(os.getenv("NVIDIA_RETRY_BACKOFF", "4"))         # 지수 백오프 기본 대기(초)
NVIDIA_MAX_TOKENS_CAP = 16384                                                  # reasoning 폭주·잘림 시 max_tokens 상한
MIN_PUBLISHABLE_CHARS = 300                                                    # 발행 최소 본문 길이(품질 가드)

# NVIDIA Visual GenAI NIM 이미지 생성 엔드포인트 — 위에서부터 시도, 실패 시 다음으로 폴백.
# 2026-12-25 기준: NVIDIA 카탈로그에서 Free Endpoint 로 표시된 이미지 모델은 nvidia/cosmos3-nano 뿐이지만
# 이 계정에서는 404 page not found(프리뷰 모델 미활성)였고, FLUX 엔드포인트는 HTTP 200 으로 호출 가능하나
# 2026-12-19 이후 NVIDIA 측 가드레일 오작동으로 모든 프롬프트가 CONTENT_FILTERED(검은 자리표시자 이미지)를 반환합니다.
# (NVIDIA 개발자 포럼 스레드 393394) → 가드레일이 복구되면 flux.2-klein-4b 부터 바로 이미지가 생성됩니다.
NVIDIA_IMAGE_ENDPOINTS = [
    {
        "name": "flux.2-klein-4b",
        "url": "https://ai.api.nvidia.com/v1/genai/black-forest-labs/flux.2-klein-4b",
        "kind": "flux",
        "payload": {"width": 1024, "height": 1024, "steps": 4},
        "max_prompt": 9000,
    },
    {
        "name": "flux-3-image-klein",
        "url": "https://ai.api.nvidia.com/v1/genai/black-forest-labs/flux-3-image-klein",
        "kind": "flux",
        "payload": {"width": 1024, "height": 1024, "steps": 50},
        "max_prompt": 1900,
    },
    {
        "name": "cosmos3-nano",
        "url": "https://ai.api.nvidia.com/v1/cosmos/nvidia/cosmos3-nano",
        "kind": "cosmos",
        "payload": {
            "model_mode": "text2image",
            "negative_prompt": "text, letters, words, watermark, logo, chart, signboard",
            "num_inference_steps": 50,
            "guidance_scale": 4,
            "resolution": "720_16_9",
        },
        "max_prompt": 6000,
    },
]

# Cloudflare Workers AI 이미지 생성 — 1순위 엔진 (무료·카드 불필요)
#   모델: @cf/black-forest-labs/flux-1-schnell
#   POST https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/@cf/black-forest-labs/flux-1-schnell
#   Body: {"prompt": "...", "steps": 4}  (prompt 최대 2048자, steps 최대 8·기본 4)
#   응답: {"result": {"image": "<base64 JPEG>"}, "success": true}  (raw 이미지 바이트 응답도 방어적으로 처리)
#   시크릿: CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN — GitHub Actions env 와 Streamlit Secrets 양쪽에서 읽음
CLOUDFLARE_IMAGE_MODEL = "@cf/black-forest-labs/flux-1-schnell"
CLOUDFLARE_MAX_PROMPT = 2048
CLOUDFLARE_IMAGE_STEPS = 4

# ─────────────────────────────────────────────
# LiteLLM 모델 매핑 (모두 NVIDIA NIM — NVIDIA_API_KEY 하나로 호출)
# ─────────────────────────────────────────────
TUNING_MODELS = {
    "GLM 5.3 Flash (NVIDIA)": {
        "model": "openai/z-ai/glm-5.3-flash",
        "env_key": "NVIDIA_API_KEY",
        "icon": "🟩",
        "color": "#76b900",
    },
    "Qwen4 35B (NVIDIA)": {
        "model": "openai/qwen/qwen4-35b-a3b",
        "env_key": "NVIDIA_API_KEY",
        "icon": "🟩",
        "color": "#76b900",
    },
}

# ─────────────────────────────────────────────
# 한국어 전용 출력 강제 규칙 — 모든 텍스트 생성 프롬프트에 공통 주입
# (이미지 생성용 [IMAGE_PROMPT: ...] 는 예외적으로 영어 유지)
# ─────────────────────────────────────────────
KOREAN_ONLY_RULE = """

[한국어 전용 출력 규칙 — 반드시 준수]
- 모든 제목, 소제목, 본문, 표, 요약, 메타데이터는 반드시 자연스러운 한국어로만 작성하세요.
- 중국어(한자) 단어·문장과 불필요한 영어 단어·문장을 절대 섞지 마세요.
  (예외: 고유명사, 필수 기술 약어 BIM·ESC·TBM·KCSC·KDS, 법령·기술 규격 코드, HTML/Markdown 태그, [IMAGE_PLACEHOLDER_n] 자리표시자, [IMAGE_PROMPT: ...] 안의 영어 이미지 프롬프트)
- 오타·어색한 외래어·중복 표현이 없도록 한국어 맞춤법을 최종 점검하세요.
- JSON 응답에서는 JSON 키와 위 예외 항목만 원형을 유지하고, 값은 모두 한국어로 작성하세요."""


def _nvidia_api_key() -> str:
    """NVIDIA_API_KEY 값을 반환합니다 (환경변수 우선, Streamlit Secrets 폴백)."""
    key = (NVIDIA_API_KEY or os.getenv("NVIDIA_API_KEY", "")).strip()
    if key:
        return key
    try:  # Streamlit 앱 런타임이면 st.secrets도 확인
        import streamlit as st
        key = str(st.secrets.get("NVIDIA_API_KEY", "") or "").strip()
    except Exception:
        key = ""
    return key


def check_api_key(env_key: str) -> bool:
    if env_key == "NVIDIA_API_KEY":
        return bool(_nvidia_api_key())
    val = os.getenv(env_key, "")
    return bool(val and len(val) > 5)


# 직전에 성공한 텍스트 모델(다음 호출부터 우선 시도) / 마지막 LLM·이미지 오류·진단 정보
_WORKING_TEXT_MODEL = ""
LAST_LLM_ERROR = ""
LAST_IMAGE_ERROR = ""
LAST_LLM_MODEL = ""
LAST_FINISH_REASON = ""

# JSON 응답이 중요한 호출(주제 선정·SEO)에서 우선 시도할 모델 순서.
# 추론(reasoning) 토큰을 많이 쓰는 모델이 max_tokens를 소진해 JSON을 중간에 잘라먹는 문제가 있어
# (2026-12-25 run 51732126436: glm-5.3-flash가 4096 토큰에서 JSON이 char 308에 끊김)
# 상대적으로 안정적인 모델을 먼저 시도하고, 실패하면 전체 체인을 순서대로 모두 시도합니다.
NVIDIA_JSON_MODELS = [
    "qwen/qwen4-35b-a3b",
    "z-ai/glm-5.3-flash",
    "minimaxai/minimax-m3.1-flash",
    "moonshotai/kimi-k3.1-pro",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
]

# 프로세스 안에서 404/410 등 영구 오류로 확인된 모델 — 이후 호출에서 즉시 건너뜁니다.
_DEAD_MODELS: set = set()


def get_last_llm_error() -> str:
    return LAST_LLM_ERROR


def get_last_image_error() -> str:
    return LAST_IMAGE_ERROR


def _clean_llm_text(text: str) -> str:
    """reasoning 모델이 섞어 내보내는 <think>...</think> 블록을 제거합니다."""
    if not text:
        return ""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()


def _nvidia_text_models() -> list:
    """시도 순서: 직전에 성공한 모델 → NVIDIA_TEXT_MODELS 순."""
    models = list(NVIDIA_TEXT_MODELS)
    if _WORKING_TEXT_MODEL in models:
        models.remove(_WORKING_TEXT_MODEL)
        models.insert(0, _WORKING_TEXT_MODEL)
    return models


def _json_text_models() -> list:
    """JSON 호출 시도 순서: 직전에 성공한 모델 → NVIDIA_JSON_MODELS → 나머지 모델."""
    models = list(NVIDIA_JSON_MODELS)
    for m in NVIDIA_TEXT_MODELS:
        if m not in models:
            models.append(m)
    if _WORKING_TEXT_MODEL in models:
        models.remove(_WORKING_TEXT_MODEL)
        models.insert(0, _WORKING_TEXT_MODEL)
    return models


_BAD_REQUEST_RE = re.compile(r"badrequesterror|invalid_request_error|error code: 400\b|\b400 bad request\b")
_PERMANENT_MODEL_ERROR_RE = re.compile(
    r"notfounderror|model[_ ]?not[_ ]?found|error code: (?:404|410)\b|\b404 not found\b|\b410 gone\b|"
    r"deprecated|no such model|model not found"
)
_AUTH_ERROR_RE = re.compile(
    r"authenticationerror|invalid api key|unauthorized|error code: (?:401|403)\b|permission denied"
)
_TRANSIENT_ERROR_RE = re.compile(
    r"timeout|timed out|apiconnectionerror|connection error|connection reset|"
    r"error code: (?:408|409|425|429|500|502|503|504)\b|rate ?limit|too many requests|"
    r"service unavailable|overloaded|temporar"
)


def _nvidia_complete_one(
    model: str,
    messages: list,
    temperature: float,
    max_tokens: int,
    timeout: float | None = None,
    disable_thinking: bool = True,
):
    """단일 NVIDIA NIM 모델 호출 → (content, finish_reason, reasoning_chars).

    추론(reasoning) 모델이 사고 토큰만 쓰다 본문을 비우거나 max_tokens 에서 잘리는 문제를 줄이려고
    chat_template_kwargs 로 thinking 을 끄고 호출합니다. 지원하지 않는 모델이 400 을 내면 파라미터를 빼고 재시도합니다.
    """
    api_key = _nvidia_api_key()
    kwargs = dict(
        model=f"openai/{model}",
        api_base=NVIDIA_API_BASE,
        api_key=api_key,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=float(timeout or NVIDIA_REQUEST_TIMEOUT),
        num_retries=0,  # LiteLLM 내부 재시도로 인한 장시간 대기 방지 (재시도는 아래 체인 로직에서 통제)
    )
    if disable_thinking:
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False, "thinking": False}}
    try:
        response = completion(**kwargs)
    except Exception as e:
        if disable_thinking and _BAD_REQUEST_RE.search(str(e).lower()):
            print(f"[NVIDIA] {model} → 사고 억제 파라미터 거부(400) — 파라미터 없이 재시도 | {str(e)[:200]}")
            kwargs.pop("extra_body", None)
            response = completion(**kwargs)
        else:
            raise
    choice = response.choices[0]
    finish_reason = getattr(choice, "finish_reason", None)
    message = choice.message
    content = _clean_llm_text(getattr(message, "content", "") or "")
    reasoning = (
        getattr(message, "reasoning_content", None)
        or getattr(message, "reasoning", None)
        or ""
    )
    if isinstance(reasoning, (list, tuple)):
        reasoning = "".join(str(x) for x in reasoning)
    return content, finish_reason, len(str(reasoning))


def _mark_success(model: str, finish_reason):
    global _WORKING_TEXT_MODEL, LAST_LLM_MODEL, LAST_FINISH_REASON, LAST_LLM_ERROR
    _WORKING_TEXT_MODEL = model
    LAST_LLM_MODEL = model
    LAST_FINISH_REASON = str(finish_reason or "")
    LAST_LLM_ERROR = ""


def _resolve_attempts(models: list | None, json_mode: bool = False) -> list:
    """죽은 모델(404 등)을 제외한 시도 목록. 전부 죽은 모델로 기억돼 있으면 기억을 비우고 다시 시도합니다."""
    if models is not None:
        base = list(models)
    else:
        base = _json_text_models() if json_mode else _nvidia_text_models()
    live = [m for m in base if m not in _DEAD_MODELS]
    if not live:
        _DEAD_MODELS.clear()
        live = base
    return live


def _iter_nvidia_responses(
    attempts: list,
    messages: list,
    temperature: float,
    max_tokens: int,
    errors: list,
    tag: str = "",
):
    """모델 체인을 타임아웃·지수 백오프 재시도·사고 억제와 함께 호출하고, 본문이 있는 응답(dict)을 하나씩 yield 합니다.

    - 404/410 등 영구 오류 모델은 _DEAD_MODELS 에 기록해 다음 호출부터 즉시 건너뜁니다.
    - 타임아웃/429/5xx/빈 응답은 NVIDIA_MAX_ATTEMPTS 만큼 지수 백오프로 재시도합니다.
    - finish_reason=length 로 본문이 비면 max_tokens 를 2배(최대 NVIDIA_MAX_TOKENS_CAP)로 올려 같은 모델을 한 번 더 시도합니다.
    - 호출부가 응답을 채택하지 않고 계속 진행하면, 잘린 응답(finish_reason=length)은 max_tokens 를 키워
      같은 모델을 한 번 더 시도한 뒤 다음 모델로 넘어갑니다.
    """
    for idx, model in enumerate(attempts):
        timeout = NVIDIA_REQUEST_TIMEOUT if idx == 0 else min(NVIDIA_REQUEST_TIMEOUT, NVIDIA_FALLBACK_TIMEOUT)
        req_max_tokens = max_tokens
        for attempt in range(1, NVIDIA_MAX_ATTEMPTS + 1):
            try:
                content, finish_reason, reasoning_len = _nvidia_complete_one(
                    model, messages, temperature, req_max_tokens, timeout=timeout
                )
            except Exception as e:
                err = f"{model} → {type(e).__name__}: {str(e)[:300]}"
                errors.append(err)
                low = str(e).lower()
                if _AUTH_ERROR_RE.search(low):
                    print(f"[NVIDIA{tag}] 인증 오류 — 다른 모델도 동일하게 실패하므로 중단 | {err}")
                    return
                if _PERMANENT_MODEL_ERROR_RE.search(low):
                    _DEAD_MODELS.add(model)
                    print(f"[NVIDIA{tag}] 사용 불가 모델(404/410 등) — 이후 호출에서 제외 | {err}")
                    break
                print(f"[NVIDIA{tag}] 호출 실패 | {err}")
                if _TRANSIENT_ERROR_RE.search(low) and attempt < NVIDIA_MAX_ATTEMPTS:
                    wait = NVIDIA_RETRY_BACKOFF * (2 ** (attempt - 1))
                    print(f"[NVIDIA{tag}] {model} 일시 오류 — {wait:.0f}초 후 재시도 ({attempt}/{NVIDIA_MAX_ATTEMPTS - 1})")
                    time.sleep(wait)
                    continue
                break
            _log_llm_call(tag, model, finish_reason, len(content), reasoning_len)
            is_length = str(finish_reason).lower() == "length"
            if not content:
                if is_length and req_max_tokens < NVIDIA_MAX_TOKENS_CAP and attempt < NVIDIA_MAX_ATTEMPTS:
                    bumped = min(req_max_tokens * 2, NVIDIA_MAX_TOKENS_CAP)
                    msg = (
                        f"{model} → 빈 응답 (finish_reason=length, reasoning_chars={reasoning_len}) "
                        f"— max_tokens {req_max_tokens}→{bumped} 로 재시도"
                    )
                    errors.append(msg)
                    print(f"[NVIDIA{tag}] {msg}")
                    req_max_tokens = bumped
                    continue
                msg = (
                    f"빈 응답 (finish_reason={finish_reason}, reasoning_chars={reasoning_len} "
                    "— reasoning 토큰만 소진되었을 수 있음)"
                )
                errors.append(f"{model} → {msg}")
                print(f"[NVIDIA{tag}] {model} → {msg}")
                if attempt < NVIDIA_MAX_ATTEMPTS:
                    wait = NVIDIA_RETRY_BACKOFF * (2 ** (attempt - 1))
                    print(f"[NVIDIA{tag}] {model} 빈 응답 — {wait:.0f}초 후 재시도")
                    time.sleep(wait)
                    continue
                break
            yield {
                "model": model,
                "content": content,
                "finish_reason": finish_reason,
                "reasoning_len": reasoning_len,
                "max_tokens": req_max_tokens,
            }
            # 호출부가 이 응답을 채택하지 않고 다음 응답을 요청한 경우
            if is_length and req_max_tokens < NVIDIA_MAX_TOKENS_CAP and attempt < NVIDIA_MAX_ATTEMPTS:
                bumped = min(req_max_tokens * 2, NVIDIA_MAX_TOKENS_CAP)
                print(
                    f"[NVIDIA{tag}] {model} 응답이 max_tokens({req_max_tokens})에서 잘림 — "
                    f"max_tokens {bumped} 로 같은 모델 재시도"
                )
                req_max_tokens = bumped
                continue
            break


def _log_llm_call(tag: str, model: str, finish_reason, content_len: int, reasoning_len: int = 0):
    """응답 원문 길이·종료 사유를 짧게 로그로 남겨 진단 가능하게 합니다."""
    print(
        f"[NVIDIA{tag}] model={model} finish_reason={finish_reason} "
        f"chars={content_len} reasoning_chars={reasoning_len}"
    )


def _nvidia_chat(
    messages: list,
    temperature: float = 0.7,
    max_tokens: int = 8192,
    models: list | None = None,
    retry_on_length: bool = False,
) -> str:
    """NVIDIA NIM(OpenAI 호환 https://integrate.api.nvidia.com/v1) 무료 모델로 채팅을 호출합니다.

    앞 모델이 404/410(폐기)·429(한도)·5xx·빈 응답·max_tokens 잘림(retry_on_length) 등으로 실패하면
    다음 모델로 자동 폴백합니다. 모든 모델이 실패하면 시도별 오류를 모아 RuntimeError를 던집니다.
    """
    global LAST_LLM_ERROR
    api_key = _nvidia_api_key()
    if not api_key:
        LAST_LLM_ERROR = "NVIDIA_API_KEY가 설정되지 않았습니다."
        raise RuntimeError(LAST_LLM_ERROR)

    attempts = _resolve_attempts(models)
    errors = []
    truncated = None  # (content, model, finish_reason)
    for res in _iter_nvidia_responses(attempts, messages, temperature, max_tokens, errors, tag=""):
        model, content, finish_reason = res["model"], res["content"], res["finish_reason"]
        if retry_on_length and str(finish_reason).lower() == "length":
            if truncated is None or len(content) > len(truncated[0]):
                truncated = (content, model, finish_reason)
            msg = (
                f"{model} → 응답이 max_tokens({res['max_tokens']})에서 잘림 "
                f"(finish_reason=length, chars={len(content)})"
            )
            errors.append(msg)
            print(f"[NVIDIA] {msg} — 다음 모델 시도")
            continue
        _mark_success(model, finish_reason)
        return content
    if truncated is not None:
        content, model, finish_reason = truncated
        print(
            f"[NVIDIA] 모든 모델이 잘렸지만 가장 긴 응답 사용 | model={model} "
            f"finish_reason={finish_reason} chars={len(content)}"
        )
        _mark_success(model, finish_reason)
        LAST_LLM_ERROR = " | ".join(errors)
        return content
    LAST_LLM_ERROR = " | ".join(errors) or "알 수 없는 오류"
    raise RuntimeError(f"NVIDIA NIM 텍스트 호출 실패 — {LAST_LLM_ERROR}")


def _strip_code_fences(text: str) -> str:
    t = (text or "").strip()
    m = re.search(r"```(?:json|JSON)?\s*(.*?)```", t, re.DOTALL)
    if m:
        return m.group(1).strip()
    return t


def _repair_truncated_json(text: str) -> str:
    """max_tokens로 중간에 잘린 JSON의 문자열·괄호를 닫아 최대한 복구합니다."""
    in_str = False
    esc = False
    stack = []
    out = []
    for ch in text:
        out.append(ch)
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in "}]":
                if stack and stack[-1] == ch:
                    stack.pop()
    if in_str:
        if out and out[-1] == "\\":
            out.pop()
        out.append('"')
    repaired = "".join(out).rstrip()
    while repaired and repaired[-1] in ",:":
        repaired = repaired[:-1].rstrip()
    repaired += "".join(reversed(stack))
    return repaired


def _parse_json_candidate(raw: str):
    """LLM 응답 원문에서 JSON 객체를 꺼냅니다. 반환: (dict | None, repaired 여부)."""
    if not raw:
        return None, False
    text = _strip_code_fences(raw)
    start = text.find("{")
    if start == -1:
        return None, False
    candidate = text[start:]
    decoder = json.JSONDecoder()
    # 1) 깨끗한 JSON (뒤에 잡설이 붙어 있어도 raw_decode로 첫 객체만 읽음)
    try:
        obj, _ = decoder.raw_decode(candidate)
        if isinstance(obj, dict):
            return obj, False
    except Exception:
        pass
    # 2) 중괄호 범위만 잘라 파싱
    end = candidate.rfind("}")
    if end != -1:
        chunk = candidate[: end + 1]
        try:
            obj = json.loads(chunk)
            if isinstance(obj, dict):
                return obj, False
        except Exception:
            pass
        # 제어문자 제거 후 재시도
        try:
            obj = json.loads(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", chunk))
            if isinstance(obj, dict):
                return obj, False
        except Exception:
            pass
    # 3) 잘린 JSON 복구 시도
    try:
        obj = json.loads(_repair_truncated_json(candidate))
        if isinstance(obj, dict):
            return obj, True
    except Exception:
        pass
    return None, False


def _nvidia_chat_json(
    messages: list,
    temperature: float = 0.7,
    max_tokens: int = 8192,
    validator=None,
    models: list | None = None,
) -> dict:
    """JSON 응답을 요구하는 NVIDIA NIM 호출.

    - 모델별로 호출하며 JSON 파싱 실패·구조 검증 실패·잘림(finish_reason=length 포함) 시 다음 모델로 넘어갑니다.
    - 모든 모델이 실패하면 마지막 수단으로 잘린 JSON 복구본을 사용합니다.
    """
    global LAST_LLM_ERROR
    api_key = _nvidia_api_key()
    if not api_key:
        LAST_LLM_ERROR = "NVIDIA_API_KEY가 설정되지 않았습니다."
        raise RuntimeError(LAST_LLM_ERROR)

    attempts = _resolve_attempts(models, json_mode=True)
    errors = []
    repaired_fallback = None  # (obj, model, finish_reason)
    for res in _iter_nvidia_responses(attempts, messages, temperature, max_tokens, errors, tag=" JSON"):
        model, content, finish_reason = res["model"], res["content"], res["finish_reason"]
        obj, repaired = _parse_json_candidate(content)
        if obj is None:
            msg = (
                f"{model} → JSON 파싱 실패 (finish_reason={finish_reason}, "
                f"chars={len(content)})"
            )
            errors.append(msg)
            print(f"[NVIDIA JSON] {msg} — 다음 모델 시도")
            continue
        if validator is not None and not validator(obj):
            msg = (
                f"{model} → JSON 구조 검증 실패 (finish_reason={finish_reason}, "
                f"chars={len(content)})"
            )
            errors.append(msg)
            print(f"[NVIDIA JSON] {msg} — 다음 모델 시도")
            continue
        if repaired:
            if repaired_fallback is None:
                repaired_fallback = (obj, model, finish_reason)
            msg = (
                f"{model} → JSON이 잘려 복구됨 (finish_reason={finish_reason}, "
                f"chars={len(content)})"
            )
            errors.append(msg)
            print(f"[NVIDIA JSON] {msg} — 더 나은 응답을 위해 다음 모델 시도")
            continue
        _mark_success(model, finish_reason)
        return obj
    if repaired_fallback is not None:
        obj, model, finish_reason = repaired_fallback
        print(
            f"[NVIDIA JSON] 모든 모델 실패 — 잘린 응답 복구본 사용 | model={model} "
            f"finish_reason={finish_reason}"
        )
        _mark_success(model, finish_reason)
        LAST_LLM_ERROR = " | ".join(errors)
        return obj
    LAST_LLM_ERROR = " | ".join(errors) or "알 수 없는 오류"
    raise RuntimeError(f"NVIDIA NIM JSON 호출 실패 — {LAST_LLM_ERROR}")


# 한국어 전용 출력 규칙(KOREAN_ONLY_RULE) 위반 점검/교정용 패턴
_HANZI_RE = re.compile(r"[\u4e00-\u9fff]+")
_MIXED_LATIN_RE = re.compile(r"[A-Za-z]{3,}(?=[가-힣])|(?<=[가-힣])[A-Za-z]{3,}")
_ALLOWED_LATIN = {
    "BIM", "ESC", "TBM", "KCSC", "KDS", "SEO", "HTML", "CSS", "JSON", "URL", "API",
    "AI", "IT", "GPS", "GNSS", "LVDT", "IPI", "CRD", "SPT", "CPT", "NMT", "TSP",
}


def find_non_korean_issues(text: str) -> list:
    """본문에 섞인 중국어(한자)와 한국어에 부자연스럽게 붙은 영어 조각을 찾아 반환합니다."""
    issues = _HANZI_RE.findall(text or "")
    for m in _MIXED_LATIN_RE.finditer(text or ""):
        token = m.group(0)
        if token.upper() not in _ALLOWED_LATIN:
            issues.append(token)
    return list(dict.fromkeys(issues))


def fix_non_korean_mixed(text: str, max_attempts: int = 2) -> str:
    """발행 전 본문에 섞인 중국어(한자)·불필요한 영어 조각을 자연스러운 한국어로 치환합니다.

    본문 전체를 다시 쓰지 않고, 문제 표현의 치환표(find→replace)만 받아 적용해
    표·태그·문장 구조가 흐트러지지 않게 합니다. 교정 후에도 한자가 남으면 마지막 수단으로 제거합니다.
    """
    for attempt in range(1, max_attempts + 1):
        issues = find_non_korean_issues(text)
        if not issues:
            print("[QA] 비한국어(한자/영어 혼입) 없음")
            return text
        print(f"[QA] 비한국어 혼입 의심 {len(issues)}건 (시도 {attempt}): {issues[:10]}")
        lines = [ln for ln in text.split("\n") if find_non_korean_issues(ln)][:20]
        context = "\n".join(f"- {ln[:600]}" for ln in lines)
        try:
            data = _nvidia_chat_json(
                [
                    {
                        "role": "system",
                        "content": "너는 한국어 교정 전문가야. 주어진 본문 조각에서 중국어(한자) 표현이나 "
                        "한국어 문장에 부자연스럽게 섞인 영어 조각을 자연스러운 한국어로 고치는 치환표만 JSON으로 만들어. "
                        "반드시 {\"replacements\": [{\"find\": \"원문 그대로의 문자열\", \"replace\": \"자연스러운 한국어\"}]} "
                        "형식으로만 응답하고, 바뀌는 부분 외의 문장은 다시 쓰지 마세요. "
                        "기술 약어(BIM, ESC, TBM, KCSC, KDS)와 단위(mm, m)는 그대로 둡니다." + KOREAN_ONLY_RULE,
                    },
                    {
                        "role": "user",
                        "content": f"【문제 표현】 {', '.join(issues[:20])}\n\n【문맥】\n{context}",
                    },
                ],
                temperature=0.2,
                max_tokens=2048,
                validator=lambda o: isinstance(o, dict) and isinstance(o.get("replacements"), list),
            )
        except Exception as e:
            print(f"[QA] 비한국어 교정 호출 실패: {e}")
            break
        applied = 0
        for item in data.get("replacements", []):
            if not isinstance(item, dict):
                continue
            find = str(item.get("find", ""))
            repl = str(item.get("replace", ""))
            if find and find != repl and find in text:
                text = text.replace(find, repl)
                applied += 1
                print(f"[QA] 교정: '{find[:40]}' → '{repl[:40]}'")
        print(f"[QA] 치환 {applied}건 적용")
        if applied == 0:
            break
    remaining = find_non_korean_issues(text)
    if remaining:
        if _HANZI_RE.search(text):
            text = re.sub(r"[\u4e00-\u9fff]+\s*", "", text)
            print(f"[QA] 잔여 한자 강제 제거 후 남은 문제: {find_non_korean_issues(text)[:10]}")
        else:
            print(f"[QA] 잔여 비한국어 조각(확인 권장): {remaining[:10]}")
    return text


# ═════════════════════════════════════════════
#  정부 공공 API 연동
# ═════════════════════════════════════════════
def fetch_kcsc_data(topic: str) -> str:
    if not KCSC_API_KEY or len(KCSC_API_KEY) < 5:
        return ""
    try:
        url = f"https://kcsc.re.kr/OpenApi/CodeList?key={KCSC_API_KEY}"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json() if "json" in resp.headers.get("content-type", "") else []
        keywords = topic.replace("(", "").replace(")", "").split()[:3]
        results = []
        if isinstance(data, list):
            for item in data:
                item_str = json.dumps(item, ensure_ascii=False)
                if any(kw in item_str for kw in keywords):
                    name = item.get("name", item.get("codeName", str(item)))
                    code = item.get("code", item.get("codeNo", ""))
                    results.append(f"- [{code}] {name}")
                if len(results) >= 10:
                    break
        if results:
            return "[국가건설기준(KCSC) 관련 기준]\n" + "\n".join(results)
    except Exception:
        pass
    return ""


def fetch_law_data(topic: str) -> str:
    if not LAW_API_KEY or len(LAW_API_KEY) < 3:
        return ""
    try:
        search_terms = ["건설", "토목", "기초", "토질", "시공"]
        query = next((t for t in search_terms if t in topic), "건설기술")
        url = (
            f"https://www.law.go.kr/DRF/lawSearch.do"
            f"?OC={LAW_API_KEY}&target=law&type=JSON"
            f"&query={requests.utils.quote(query)}&display=5"
        )
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        laws = data.get("LawSearch", {}).get("law", [])
        if isinstance(laws, dict):
            laws = [laws]
        results = []
        for law in laws[:5]:
            name = law.get("법령명한글", law.get("lawName", ""))
            if name:
                results.append(f"- {name}")
        if results:
            return "[관련 법령 정보]\n" + "\n".join(results)
    except Exception:
        pass
    return ""


def fetch_qnet_data() -> str:
    if not DATA_GO_KR_API_KEY or len(DATA_GO_KR_API_KEY) < 5:
        return ""
    try:
        url = (
            f"https://apis.data.go.kr/B490007/qualExamSchd/getQualExamSchdList"
            f"?ServiceKey={DATA_GO_KR_API_KEY}&numOfRows=5&pageNo=1&dataFormat=json"
            f"&implYy=2025&qualgbCd=T"
        )
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        items = data.get("body", {}).get("items", [])
        results = []
        for item in items[:5]:
            name = item.get("jmNm", "")
            desc = item.get("implSeqNm", "")
            dt = item.get("docExamDt", "")
            if name and "토목" in name:
                results.append(f"- {name} {desc}: {dt}")
        if results:
            return "[국가기술자격 시험일정]\n" + "\n".join(results)
    except Exception:
        pass
    return ""


def collect_gov_data(topic: str) -> tuple[str, int]:
    sections, count = [], 0
    for fn, args in [
        (fetch_kcsc_data, (topic,)),
        (fetch_law_data, (topic,)),
        (fetch_qnet_data, ()),
    ]:
        r = fn(*args)
        if r:
            sections.append(r)
            count += r.count("\n")
    return "\n\n".join(sections), count


# ═════════════════════════════════════════════
#  2단계: NVIDIA NIM 초안 작성
# ═════════════════════════════════════════════
def analyze_competitors_with_deepseek(topic: str, competitor_texts: list[str]) -> str:
    """스크래핑한 경쟁 블로그 본문들을 분석하여 장점과 보완점(단점)을 추출합니다. (NVIDIA NIM)"""
    if not competitor_texts:
        return ""
        
    combined_text = "\n\n---\n\n".join(competitor_texts)
    
    return _nvidia_chat(
        [
            {"role": "system", "content": """Role: 너는 최고의 SEO 및 블로그 마케팅 전문가야.
Goal: 주어진 상위 노출 경쟁 블로그 글들을 분석하여, 우리가 작성할 새로운 글이 이들을 압도할 수 있도록 벤치마킹 전략(장점 흡수, 단점 보완)을 3~4줄로 요약해 줘.
작성 규칙:
1. 경쟁 글들의 훌륭한 점(훅, 구조 등)을 파악하세요.
2. 경쟁 글들의 부족한 점(전문성, 최신 데이터 부재, 가독성 등)을 날카롭게 지적하세요.
3. 최종적으로 '새로운 글이 취해야 할 핵심 전략'을 명확히 제시하세요.""" + KOREAN_ONLY_RULE},
            {"role": "user", "content": f"주제: {topic}\n\n【경쟁 블로그 본문 샘플】\n{combined_text}\n\n위 내용들을 바탕으로 벤치마킹 분석을 작성해 주세요."},
        ],
        temperature=0.6,
        max_tokens=4096,
        retry_on_length=True,
    )
    
def auto_pick_topic(topics_data: dict) -> str:
    """제안된 6개의 주제 중 가장 흥미롭고 조회수가 잘 나올 법한 주제를 AI가 하나 고릅니다."""
    exam = topics_data.get("exam", [])
    field = topics_data.get("field", [])
    all_topics = exam + field
    if not all_topics:
        return ""
    
    topics_list_str = "\n".join([f"- {t}" for t in all_topics])
    
    picked = _nvidia_chat(
        [
            {"role": "system", "content": "너는 20년 경력의 베테랑 토목공학 기술자이자 파워 블로거야. 아래 제안된 6개의 블로그 주제 후보 중, 현재 건설 트렌드와 독자들의 관심도를 고려했을 때 가장 '조회수가 높고 유익할 것 같은' 주제를 딱 하나만 골라줘. 반드시 주제 명칭만 그대로 응답해." + KOREAN_ONLY_RULE},
            {"role": "user", "content": f"주제 후보 목록:\n{topics_list_str}"},
        ],
        temperature=0.7,
        max_tokens=4096,
        retry_on_length=True,
    )
    # 만약 AI가 서술형으로 답변했을 경우를 대비해 목록에 있는지 확인
    for t in all_topics:
        if t in picked:
            return t
    return all_topics[0] # 실패 시 첫 번째 주제 반환


def generate_draft(topic: str, anchor_text: str, gov_data: str = "", competitor_analysis: str = "") -> str:
    gov_section = f"\n\n【3. 정부 공공 데이터】\n{gov_data}" if gov_data else ""
    comp_section = f"\n\n【4. 경쟁 블로그 분석 및 벤치마킹 전략】\n{competitor_analysis}" if competitor_analysis else ""
    
    return _nvidia_chat(
        [
            {"role": "system", "content": """Role: 너는 스타 칼럼니스트야.
Goal: 선택된 주제와 API 데이터, 그리고 경쟁사 분석 데이터를 바탕으로 상위 노출을 싹쓸이할 전문적인 기술 칼럼 초안을 작성해 줘.

작성 규칙:
1. **자기소개 금지**: "안녕하세요, 10년 차 블로거입니다" 같은 불필요한 서두는 절대 쓰지 마세요. 바로 본론으로 들어가세요.
2. 서론, 본론(핵심 내용 3~4개 소제목), 결론 구조로 작성하세요.
3. 각 소제목은 ## 으로 시작하세요.
4. 전문 용어는 괄호로 쉬운 설명을 덧붙이세요.
5. 분량은 1500~2000자 내외로 작성하세요.
6. 기출문제 데이터를 참고하여 실제 시험 출제 내용을 자연스럽게 녹이세요.
7. 정부 공공 데이터(건설기준, 법령, 시험일정)가 제공되면 근거자료로 인용하세요.
8. 복잡한 수치/법령 조항은 HTML 표나 불렛 포인트로 정리하세요.
9. **경쟁사 분석 전략 반영**: 제공된 벤치마킹 전략을 철저히 반영하여 기존 상위 글들의 단점을 완벽히 보완하세요.""" + KOREAN_ONLY_RULE},
            {"role": "user", "content": f"블로그 주제: {topic}\n\n【1. 기출문제 데이터】\n{anchor_text[:8000]}{gov_section}{comp_section}\n\n위 데이터를 종합 참고하여 블로그 포스팅 초안을 작성해 주세요."},
        ],
        temperature=0.7,
        max_tokens=8192,
        retry_on_length=True,
    )


# ═════════════════════════════════════════════
#  3단계: NVIDIA NIM 기술적 비판
# ═════════════════════════════════════════════
def critique_with_qwen(draft: str, topic: str) -> str:
    """NVIDIA NIM 편집장이 초안을 기술적으로 비판합니다. (함수명은 호환을 위해 유지)"""
    return _nvidia_chat(
        [
            {"role": "system", "content": """Role: 너는 10년 차 전문 블로거이자 대학교수, 국토부 전문 자문위원이야.
Goal: 초안의 기술적 논리와 가독성을 매섭게 비판해. 그리고 글의 이해를 돕기 위해 시각 자료가 필요한 곳을 1~3군데 선정해. 각 위치마다 [IMAGE_PROMPT: 여기에 영어로 이미지 생성용 프롬프트 작성] 형태로 정확히 어떤 사진/그림이 들어가야 할지 아이디어를 제시해 줘. 너무 많은 사진은 지양해.

프롬프트(IMAGE_PROMPT) 작성 가이드:
1. **무조건 실사 사진(Photographic)만 요청**: 건설 현장의 전경, 작업 중인 기계, 자연스러운 풍경 등 "글자가 전혀 필요 없는 실제 사진"만 묘사하세요.
2. **모든 문자/언어 배제**: 영어, 한글, 중국어를 포함한 그 어떤 형태의 글자도 이미지에 나타나지 않도록 프롬프트를 구성하세요.
3. **도표/도면/인포그래픽 금지**: 글자가 조금이라도 들어갈 여지가 있는 도표(Chart), 설계도(Blueprint), 표지판, 전광판 등은 완전히 제외하세요.
4. **품질 키워드 필수**: 'High quality photograph', 'photorealistic', 'cinematic lighting', 'no text', 'no letters'를 프롬프트 끝에 반드시 포함하세요.

비판 기준:
1. **기술적 오류**: 공학적으로 틀린 설명, 잘못된 공식/수치
2. **법령 수치 오기입**: 법령 조항 번호, 기준값, 연도 등의 오류
3. **논리적 허점**: 논리 비약, 근거 없는 주장, 인과관계 오류
4. **구조적 문제**: 서론/본론/결론의 균형, 소제목 연결성
5. **독자 관점**: 이해하기 어려운 표현, 불필요한 전문어 남용

반드시 아래 형식으로 응답하세요:

## 📋 비판 요약
(전체 초안에 대한 1~2줄 총평)

## ❌ 발견된 문제점
1. [문제 유형] 구체적 문제 설명
2. ...

## 🖼️ 추천 시각 자료 (1~3개)
1. 문맥 설명: ... -> [IMAGE_PROMPT: Detailed English Prompt Here]

## ✏️ 수정 가이드
1. 해당 문제에 대한 구체적 수정 방향""" + KOREAN_ONLY_RULE},
            {"role": "user", "content": f"블로그 주제: {topic}\n\n아래 초안을 비판해 주세요:\n\n{draft}"},
        ],
        temperature=0.4,
        max_tokens=8192,
        retry_on_length=True,
    )


# ═════════════════════════════════════════════
#  이미지 호스팅 — GitHub 리포 blog_images/ → raw.githubusercontent.com
# ═════════════════════════════════════════════
#  · GitHub Actions 러너(GITHUB_ACTIONS=true, persist-credentials: true, contents: write)에서는
#    생성 이미지를 blog_images/{ts}_{idx}_{hash}.jpg 로 리사이즈·압축해 커밋·푸시하고
#    https://raw.githubusercontent.com/<repo>/<branch>/blog_images/<file> 공개 URL 을 반환한다.
#    (커밋 메시지에 [skip ci] 를 붙여 워크플로 재트리거를 막고, push 전 pull --rebase 로 충돌을 피한다.)
#  · git push 가 불가능한 환경(Streamlit Cloud·로컬)은 freeimage.host 를 시도하고,
#    실패하면 data: URI 폴백 없이 빈 문자열을 반환해 이미지만 생략한다.
#    (2MB대 base64 data: URI 는 Blogger API 가 'Request contains an invalid argument.' 로 거부한다.)
BLOG_IMAGE_DIR = "blog_images"
BLOG_IMAGE_MAX_SIDE = 1024
BLOG_IMAGE_JPEG_QUALITY = 85
BLOG_IMAGE_URL_VERIFY_ATTEMPTS = 8
BLOG_IMAGE_URL_VERIFY_DELAY = 2.0
FREEIMAGE_API_URL = "https://freeimage.host/api/1/upload"
FREEIMAGE_API_KEY = "6d207e02198a847aa98d0a2a901485a5"


def _blog_image_repo_and_branch() -> tuple:
    repo = (os.getenv("GITHUB_REPOSITORY", "") or "").strip() or "dongwhiyang/project-somin"
    branch = (os.getenv("BLOG_IMAGE_BRANCH", "") or "").strip()
    if not branch:
        branch = (os.getenv("GITHUB_REF_NAME", "") or "").strip() or "main"
        # PR 브랜치·태그 등 'main' 이 아닌 ref 는 원본 블로그 이미지 경로로 쓰지 않는다.
        if branch != "main":
            branch = "main"
    return repo, branch


def _run_git(args, timeout: int = 90):
    """git 명령 실행 → (returncode, stdout, stderr). 예외는 실패 코드로 반환."""
    try:
        proc = subprocess.run(
            ["git"] + list(args),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as e:
        return 1, "", f"{type(e).__name__}: {e}"


def git_push_available() -> bool:
    """GitHub Actions 러너에서 git push 가 가능한지 확인한다(로컬·Streamlit 은 False)."""
    if (os.getenv("GITHUB_ACTIONS", "") or "").lower() != "true":
        return False
    code, out, err = _run_git(["remote", "get-url", "origin"], timeout=15)
    if code != 0 or "github.com" not in out:
        print(f"[BlogImage] git 원격 확인 실패(code={code}, out={out[:120]!r}, err={err[:160]!r}) — GitHub 이미지 호스팅 불가", flush=True)
        return False
    return True


def _compress_blog_image(src_path: str, dst_path: str) -> bool:
    """삽화를 최대 1024px JPEG(품질 85)로 리사이즈·압축한다. Pillow 가 없거나 실패하면 False."""
    try:
        from PIL import Image
        os.makedirs(os.path.dirname(dst_path), exist_ok=True)
        with Image.open(src_path) as im:
            im = im.convert("RGB")
            w, h = im.size
            scale = min(1.0, float(BLOG_IMAGE_MAX_SIDE) / float(max(w, h) or 1))
            if scale < 1.0:
                im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
            im.save(dst_path, format="JPEG", quality=BLOG_IMAGE_JPEG_QUALITY, optimize=True)
        return True
    except Exception as e:
        print(f"[BlogImage] Pillow 압축 실패({type(e).__name__}: {str(e)[:160]}) — 원본 복사로 대체", flush=True)
        return False


def _verify_public_image_url(url: str, attempts: int = None, delay: float = None) -> bool:
    """raw.githubusercontent.com URL 이 HTTP 200 으로 접근되는지 가볍게 확인한다(CDN 전파 지연 대비 재시도)."""
    attempts = int(attempts or BLOG_IMAGE_URL_VERIFY_ATTEMPTS)
    delay = float(BLOG_IMAGE_URL_VERIFY_DELAY if delay is None else delay)
    for attempt in range(1, attempts + 1):
        try:
            res = requests.get(url, timeout=15, stream=True)
            status = getattr(res, "status_code", 0)
            try:
                res.close()
            except Exception:
                pass
            if status == 200:
                print(f"[BlogImage] 공개 URL 확인 HTTP 200 (시도 {attempt}/{attempts}): {url}", flush=True)
                return True
            print(f"[BlogImage] 공개 URL HTTP {status} (시도 {attempt}/{attempts}): {url}", flush=True)
        except Exception as e:
            print(f"[BlogImage] 공개 URL 확인 오류({type(e).__name__}: {str(e)[:120]}) (시도 {attempt}/{attempts})", flush=True)
        if attempt < attempts:
            time.sleep(delay)
    return False


def upload_image_to_github_repo(local_path: str, idx: int = 0, commit_message: str = None) -> str:
    """생성 이미지를 리포 blog_images/ 로 복사·압축해 커밋·푸시하고 raw.githubusercontent.com URL 을 반환.

    GitHub Actions 러너가 아니거나 어느 단계든 실패하면 빈 문자열을 반환한다(data: URI 폴백 없음).
    """
    if not git_push_available():
        print("[BlogImage] GitHub push 불가 환경 — GitHub 이미지 호스팅을 건너뜁니다", flush=True)
        return ""
    if not local_path or not os.path.exists(local_path):
        print(f"[BlogImage] 이미지 파일 없음: {local_path}", flush=True)
        return ""

    repo, branch = _blog_image_repo_and_branch()
    try:
        with open(local_path, "rb") as f:
            raw = f.read()
        digest = hashlib.sha1(raw).hexdigest()[:8]
        src_size = len(raw)
    except Exception as e:
        print(f"[BlogImage] 이미지 읽기 실패({type(e).__name__}: {e}): {local_path}", flush=True)
        return ""

    stem = f"{int(time.time())}_{int(idx)}_{digest}"
    dst_path = os.path.join(BLOG_IMAGE_DIR, f"{stem}.jpg")
    used_original = False
    if not _compress_blog_image(local_path, dst_path):
        # Pillow 미설치/실패 시 원본 확장자를 유지해 복사(확장자와 실제 포맷 불일치 방지)
        ext = os.path.splitext(local_path)[1].lower().lstrip(".") or "jpg"
        if ext == "jpeg":
            ext = "jpg"
        dst_path = os.path.join(BLOG_IMAGE_DIR, f"{stem}.{ext}")
        os.makedirs(BLOG_IMAGE_DIR, exist_ok=True)
        shutil.copyfile(local_path, dst_path)
        used_original = True
    try:
        dst_size = os.path.getsize(dst_path)
    except Exception:
        dst_size = 0
    print(
        f"[BlogImage] 이미지 {idx} 준비: {dst_path} ({src_size} bytes → {dst_size} bytes"
        f"{' · 원본 복사' if used_original else ' · JPEG Q' + str(BLOG_IMAGE_JPEG_QUALITY)})",
        flush=True,
    )

    message = commit_message or f"chore: add blog image {idx} [skip ci]"
    if "[skip ci]" not in message:
        message = f"{message} [skip ci]"

    # 1) 원격이 앞서 있을 수 있으니 rebase 로 맞춘 뒤 2) 이미지만 add/commit 3) push
    code, out, err = _run_git(["pull", "--rebase", "--autostash", "origin", branch], timeout=120)
    if code != 0:
        print(f"[BlogImage] git pull --rebase 실패(code={code}): {(err or out)[:300]}", flush=True)
        _run_git(["rebase", "--abort"], timeout=30)
    else:
        print(f"[BlogImage] git pull --rebase OK", flush=True)

    code, out, err = _run_git(["add", "--", dst_path], timeout=30)
    if code != 0:
        print(f"[BlogImage] git add 실패(code={code}): {(err or out)[:300]}", flush=True)
        return ""

    code, out, err = _run_git(
        [
            "-c", "user.name=github-actions[bot]",
            "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-m", message, "--", dst_path,
        ],
        timeout=60,
    )
    combined = f"{out}\n{err}"
    if code != 0 and "nothing to commit" not in combined and "no changes added" not in combined:
        print(f"[BlogImage] git commit 실패(code={code}): {combined[:300]}", flush=True)
        return ""
    print(f"[BlogImage] git commit: {message}", flush=True)

    push_ok = False
    for attempt in (1, 2):
        code, out, err = _run_git(["push", "origin", f"HEAD:{branch}"], timeout=120)
        if code == 0:
            push_ok = True
            print(f"[BlogImage] git push origin HEAD:{branch} OK (시도 {attempt}): {dst_path}", flush=True)
            break
        print(f"[BlogImage] git push 실패(code={code}, 시도 {attempt}): {(err or out)[:300]}", flush=True)
        if attempt == 1:
            code2, out2, err2 = _run_git(["pull", "--rebase", "--autostash", "origin", branch], timeout=120)
            if code2 != 0:
                print(f"[BlogImage] push 재시도 전 rebase 실패(code={code2}): {(err2 or out2)[:300]}", flush=True)
                _run_git(["rebase", "--abort"], timeout=30)
                break
    if not push_ok:
        return ""

    raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{BLOG_IMAGE_DIR}/{os.path.basename(dst_path)}"
    if not _verify_public_image_url(raw_url):
        print(f"[BlogImage] 공개 URL 이 HTTP 200 으로 확인되지 않아 이미지를 생략합니다: {raw_url}", flush=True)
        return ""
    print(f"[BlogImage] 공개 이미지 URL: {raw_url}", flush=True)
    return raw_url


def upload_to_freeimage(img_path: str) -> str:
    """freeimage.host 업로드(로컬·Streamlit 등 git push 불가 환경용). 결과를 항상 로그로 남긴다."""
    try:
        with open(img_path, "rb") as f:
            b64_data = base64.b64encode(f.read()).decode("utf-8")
        res = requests.post(
            FREEIMAGE_API_URL,
            data={"key": FREEIMAGE_API_KEY, "action": "upload", "source": b64_data},
            timeout=30,
        )
        print(
            f"[BlogImage] freeimage.host HTTP {res.status_code}: {(getattr(res, 'text', '') or '')[:200]}",
            flush=True,
        )
        if res.status_code == 200:
            return res.json().get("image", {}).get("url", "") or ""
    except Exception as e:
        print(f"[BlogImage] freeimage.host 오류: {type(e).__name__}: {str(e)[:200]}", flush=True)
    return ""


def upload_image_for_blog(local_path: str, idx: int = 0) -> str:
    """삽화 1장을 공개 URL 로 호스팅한다.

    GitHub 리포(1순위) → freeimage.host(2순위) → 실패 시 빈 문자열.
    data: URI 폴백은 하지 않는다(Blogger API 가 거대한 data: URI 본문을 거부함).
    """
    url = upload_image_to_github_repo(local_path, idx)
    if url:
        return url
    url = upload_to_freeimage(local_path)
    if url:
        print(f"[BlogImage] freeimage.host 대체 사용: {url}", flush=True)
        return url
    print(
        f"[BlogImage] 이미지 {idx} 호스팅 실패 — data: URI 폴백 없이 이미지만 생략합니다: {local_path}",
        flush=True,
    )
    return ""


# ═════════════════════════════════════════════
#  3단계: NVIDIA NIM 재수정 (통합 비판 수용)
# ═════════════════════════════════════════════
def revise_with_deepseek(draft: str, critique: str, topic: str, image_paths: list = None) -> str:
    """통합 비판을 반영하여 NVIDIA NIM이 블로그 형식의 최종본을 작성합니다. (함수명은 호환을 위해 유지)"""
    
    img_info = ""
    if image_paths:
        img_info = "\n\n【사용 가능한 삽화 목록】\n"
        for i, path in enumerate(image_paths):
            img_info += f"- 이미지 {i}: {path} 관련 삽화 -> 본문에 [IMAGE_PLACEHOLDER_{i}] 라고 기재하세요.\n"
        img_info += "\n(중요: 위 [IMAGE_PLACEHOLDER_idx] 태그를 본문의 가장 적절한 위치에 삽입하세요. 해당 위치에 나중에 실제 이미지가 들어갈 예정입니다.)"
    else:
        img_info = "\n\n(참고: 사용 가능한 삽화 파일이 없습니다. 이번 글에는 이미지를 넣지 않으므로 [IMAGE_PLACEHOLDER_idx] 같은 태그나 자리표시자를 절대 쓰지 마세요.)"

    final_text = _nvidia_chat(
        [
            {"role": "system", "content": """Role: 너는 스타 IT/기술 블로거이자 전문 에디터야.
Goal: 제공된 초안과 비판 내용을 바탕으로 완성형 블로그 포스팅을 작성해 줘.

작성 및 수정 규칙:
1. **자기소개 금지**: 글 시작 부분에 본인 소개 문구는 절대 넣지 마세요.
2. **문체**: 친근한 경어체(~해요, ~입니다)를 사용하세요. 
3. **이미지 배치**: 삽화 목록이 제공된 경우에만 해당 [IMAGE_PLACEHOLDER_idx] 태그를 본문의 맥락에 맞는 위치(소제목 아래 등)에 삽입하세요. 삽화가 없으면 이미지 태그·자리표시자를 넣지 마세요.
4. **구조**: ## 소제목, 표(table), 리스트를 활용하여 가독성을 높이세요.
5. **최종본만 출력**: 다른 설명 없이 본문만 응답하세요.""" + KOREAN_ONLY_RULE},
            {"role": "user", "content": f"주제: {topic}\n\n【원본 초안】\n{draft}\n\n【통합 비판 가이드】\n{critique}{img_info}\n\n위 내용을 바탕으로 블로그 글을 작성해 주세요."},
        ],
        temperature=0.6,
        max_tokens=8192,
        retry_on_length=True,
    )
    
    # 사후 처리: 플레이스홀더를 실제 이미지 태그로 치환 (호스팅 실패 시 이미지 생략 — data: URI 폴백 금지)
    if image_paths:
        for i, path in enumerate(image_paths):
            try:
                public_url = upload_image_for_blog(path, i)
                img_tag = f"![삽화 {i}]({public_url})" if public_url else ""
                final_text = final_text.replace(f"[IMAGE_PLACE_HOLDER_{i}]", img_tag)
                final_text = final_text.replace(f"[IMAGE_PLACEHOLDER_{i}]", img_tag)
            except Exception as e:
                print(f"[BlogImage] 이미지 {i} 치환 실패({type(e).__name__}: {e}) — 생략", flush=True)
                continue

    # 기타 잔여 태그 제거 (이미지 생성·호스팅 실패 시 남는 자리표시자도 함께 제거)
    final_text = re.sub(r'\[IMAGE_PLACE_?HOLDER_\d+\]', '', final_text)
    final_text = re.sub(r'\[IMAGE_PROMPT:.*?\]', '', final_text, flags=re.DOTALL)
    # 방어: 어떤 경로로든 data: URI 이미지가 들어오면 제거
    final_text = re.sub(r'!\[[^\]]*\]\(data:[^)]*\)', '', final_text).strip()
    
    return final_text


# ═════════════════════════════════════════════
#  4-B단계: NVIDIA NIM 가독성/구조 비판
# ═════════════════════════════════════════════
def critique_with_mistral_small(draft: str, topic: str) -> str:
    """NVIDIA NIM 편집장이 초안의 가독성과 문체를 비판합니다. (함수명은 호환을 위해 유지)"""
    return _nvidia_chat(
        [
            {"role": "system", "content": """Role: 너는 10년 차 전문 블로거이자 대학교수, 국토부 전문 자문위원이야.
Goal: 초안의 기술적 논리와 가독성을 매섭게 비판해. 그리고 글의 이해를 돕기 위해 시각 자료가 필요한 곳을 1~3군데 선정해. 각 위치마다 [IMAGE_PROMPT: 여기에 영어로 이미지 생성용 프롬프트 작성] 형태로 정확히 어떤 사진/그림이 들어가야 할지 아이디어를 제시해 줘. 너무 많은 사진은 지양해.

프롬프트(IMAGE_PROMPT) 작성 가이드:
1. **무조건 실사 사진(Photographic)만 요청**: 건설 현장의 전경, 작업 중인 기계, 자연스러운 풍경 등 "글자가 전혀 필요 없는 실제 사진"만 묘사하세요.
2. **모든 문자/언어 배제**: 영어, 한글, 중국어를 포함한 그 어떤 형태의 글자도 이미지에 나타나지 않도록 프롬프트를 구성하세요.
3. **도표/도면/인포그래픽 금지**: 글자가 조금이라도 들어갈 여지가 있는 도표(Chart), 설계도(Blueprint), 표지판, 전광판 등은 완전히 제외하세요.
4. **품질 키워드 필수**: 'High quality photograph', 'photorealistic', 'cinematic lighting', 'no text', 'no letters'를 프롬프트 끝에 반드시 포함하세요.

비판 기준:
1. **도입부 매력도**: 독자의 시선을 끄는가?
2. **문맥 흐름**: 단락 간 연결이 자연스러운가?
3. **가독성**: 문장이 너무 길거나 복잡하지 않은가?
4. **대중성**: 전문 용어만 나열되지 않고 쉽게 읽히는가?

아래 형식으로 응답하세요:
## 🎨 가독성/문체 비판 요약
(1~2줄 총평)
## ❌ 아쉬운 점
1. ...
## 🖼️ 추천 시각 자료 (1~3개)
1. 문맥 설명: ... -> [IMAGE_PROMPT: Detailed English Prompt Here]
## ✏️ 개선 방향
1. ...""" + KOREAN_ONLY_RULE},
            {"role": "user", "content": f"블로그 주제: {topic}\n\n아래 초안을 비판해 주세요:\n\n{draft}"},
        ],
        temperature=0.4,
        max_tokens=8192,
        retry_on_length=True,
    )


# ═════════════════════════════════════════════
#  교차 비판 안전 실행 + 발행 품질 가드
# ═════════════════════════════════════════════
CRITIQUE_SKIPPED_NOTICE = (
    "(비판 단계를 건너뜀 — 추가 비판 없이 원본 초안을 바탕으로 최종본을 작성하세요.)"
)


def is_publishable_text(text: str) -> bool:
    """발행 전 품질 가드: 본문이 비었거나 너무 짧으면 발행하지 않습니다."""
    return len((text or "").strip()) >= MIN_PUBLISHABLE_CHARS


def run_cross_critique(draft: str, topic: str) -> dict:
    """기술/논리 비판과 가독성/문체 비판을 병렬로 실행하고, 실패해도 예외를 던지지 않습니다.

    - 한쪽만 성공하면 성공한 비판만 사용합니다.
    - 둘 다 실패하면 combined="" 를 반환하고, 호출부는 비판 단계를 건너뛰고 초안 기반으로 계속 진행합니다.
    반환: {"combined": str, "tech_ok": bool, "style_ok": bool, "errors": [str]}
    """
    import concurrent.futures

    def _run(name, fn):
        try:
            text = (fn(draft, topic) or "").strip()
            if not text:
                return name, "", "빈 응답"
            return name, text, None
        except Exception as e:
            return name, "", f"{type(e).__name__}: {str(e)[:400]}"

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(_run, "tech", critique_with_qwen),
            executor.submit(_run, "style", critique_with_mistral_small),
        ]
        for fut in futures:
            name, text, err = fut.result()
            results[name] = (text, err)

    tech_text, tech_err = results.get("tech", ("", "실행되지 않음"))
    style_text, style_err = results.get("style", ("", "실행되지 않음"))
    errors = []
    if tech_err:
        errors.append(f"기술/논리 비판 실패: {tech_err}")
    if style_err:
        errors.append(f"가독성/문체 비판 실패: {style_err}")
    for e in errors:
        print(f"[Critique] {e}")

    parts = []
    if tech_text:
        parts.append(f"【기술/논리 비판 (NVIDIA NIM)】\n{tech_text}")
    if style_text:
        parts.append(f"【가독성/문체 비판 (NVIDIA NIM)】\n{style_text}")
    combined = "\n\n".join(parts)
    if not combined:
        print("[Critique] 두 비판 모두 실패 — 비판 단계를 건너뛰고 초안 기반으로 최종본을 작성합니다.")
    elif len(parts) == 1:
        print("[Critique] 한쪽 비판만 성공 — 성공한 비판만 반영합니다.")
    return {
        "combined": combined,
        "tech_ok": bool(tech_text),
        "style_ok": bool(style_text),
        "errors": errors,
    }


# ═════════════════════════════════════════════
#  이미지 생성: Cloudflare Workers AI(flux-1-schnell) 1순위 → NVIDIA Visual GenAI NIM 폴백
#  (호환을 위해 함수명 generate_image_from_nvidia 는 유지)
# ═════════════════════════════════════════════
IMAGE_PROMPT_SUFFIX = (
    "strictly no text, no letters, no words, no symbols, "
    "no signs, no labels, photorealistic, clean composition"
)


def _secret_or_env(name: str) -> str:
    """환경변수 우선, 없으면 Streamlit Secrets 에서 값을 읽습니다."""
    val = (os.getenv(name, "") or "").strip()
    if val:
        return val
    try:  # Streamlit 앱 런타임이면 st.secrets도 확인
        import streamlit as st
        val = str(st.secrets.get(name, "") or "").strip()
    except Exception:
        val = ""
    return val


def _cloudflare_credentials() -> tuple:
    return (
        _secret_or_env("CLOUDFLARE_ACCOUNT_ID"),
        _secret_or_env("CLOUDFLARE_API_TOKEN"),
    )


def cloudflare_image_configured() -> bool:
    """Cloudflare Workers AI 이미지 생성에 필요한 시크릿 2개가 모두 있는지."""
    account_id, api_token = _cloudflare_credentials()
    return bool(account_id and api_token)


def _cloudflare_image_url(account_id: str) -> str:
    return (
        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/"
        f"{CLOUDFLARE_IMAGE_MODEL}"
    )


def _build_cloudflare_prompt(prompt: str) -> str:
    """flux-1-schnell prompt 최대 2048자 제한을 지켜 영문 프롬프트 + 안전 접미사를 만듭니다."""
    suffix = f", {IMAGE_PROMPT_SUFFIX}"
    base = re.sub(r"\s+", " ", prompt or "").strip() or "civil engineering construction site illustration"
    limit = max(1, CLOUDFLARE_MAX_PROMPT - len(suffix))
    if len(base) > limit:
        base = base[:limit].rstrip(" ,;")
    return f"{base}{suffix}"


def _decode_cloudflare_image(response) -> tuple:
    """Cloudflare 응답을 이미지 바이트로 변환합니다.

    JSON `{"result": {"image": "<base64>"}, "success": true}` 와 raw 이미지 바이트 응답을
    모두 안전하게 처리합니다. 반환: (image_bytes, error_message)
    """
    content = getattr(response, "content", b"") or b""
    headers = getattr(response, "headers", None)
    try:
        content_type = str(headers.get("Content-Type", "") or "").lower() if headers is not None else ""
    except Exception:
        content_type = ""

    stripped = content.lstrip()
    looks_json = stripped[:1] == b"{" or "json" in content_type
    raw_is_image = (
        content[:3] == b"\xff\xd8\xff"        # JPEG
        or content[:8] == b"\x89PNG\r\n\x1a\n"  # PNG
        or content[:4] == b"RIFF"              # WebP
        or content_type.startswith("image/")
    )
    if raw_is_image and not looks_json:
        return content, ""

    data = None
    try:
        data = response.json()
    except Exception:
        try:
            data = json.loads(content.decode("utf-8", "ignore"))
        except Exception:
            data = None

    if isinstance(data, dict):
        if data.get("success") is False:
            errs = data.get("errors") or data.get("messages") or ""
            return b"", f"cloudflare success=false: {str(errs)[:200]}"
        result = data.get("result")
        b64 = ""
        if isinstance(result, dict):
            b64 = result.get("image") or ""
        if not b64 and isinstance(data.get("image"), str):
            b64 = data["image"]
        if isinstance(b64, str) and b64.strip():
            b64 = b64.strip()
            if b64.startswith("data:"):
                b64 = b64.split(",", 1)[-1]
            try:
                return base64.b64decode(b64), ""
            except Exception as e:
                return b"", f"cloudflare base64 디코딩 실패: {type(e).__name__}: {str(e)[:120]}"
        return b"", f"cloudflare result.image 없음: {str(data)[:160]}"

    if content and not content_type.startswith("text/"):
        # JSON 도 이미지 시그니처도 아니지만 텍스트가 아니면 raw 이미지로 간주
        return content, ""
    return b"", f"cloudflare 응답 해석 불가 (Content-Type={content_type or '없음'}, {len(content)} bytes)"


def _cloudflare_generate_image(prompt: str, idx: int) -> tuple:
    """Cloudflare Workers AI flux-1-schnell 로 삽화 1장 생성. 반환: (파일경로, 오류문자열)."""
    account_id, api_token = _cloudflare_credentials()
    if not (account_id and api_token):
        return "", "Cloudflare 시크릿(CLOUDFLARE_ACCOUNT_ID/CLOUDFLARE_API_TOKEN) 미설정"

    url = _cloudflare_image_url(account_id)
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {
        "prompt": _build_cloudflare_prompt(prompt),
        "steps": CLOUDFLARE_IMAGE_STEPS,
    }
    try:
        print("[Cloudflare image] 시도: flux-1-schnell")
        response = requests.post(url, headers=headers, json=payload, timeout=180)
        print(f"[Cloudflare image] HTTP {response.status_code}")
        if response.status_code != 200:
            msg = f"cloudflare HTTP {response.status_code}: {(getattr(response, 'text', '') or '')[:200]}"
            print(f"Cloudflare image 오류 {msg}")
            return "", msg

        img_content, decode_err = _decode_cloudflare_image(response)
        if not img_content:
            msg = f"cloudflare: 이미지 없음 ({decode_err})"
            print(f"Cloudflare image 오류 {msg}")
            return "", msg

        os.makedirs("images", exist_ok=True)
        filename = f"images/generated_{int(time.time())}_{idx}.jpg"
        with open(filename, "wb") as f:
            f.write(img_content)
        print(f"Successfully saved image (Cloudflare/flux-1-schnell): {filename}")
        return filename, ""
    except Exception as e:
        msg = f"cloudflare: {type(e).__name__}: {str(e)[:200]}"
        print(f"Cloudflare image generation failed: {e}")
        return "", msg


def generate_image_from_cloudflare(prompt: str, idx: int) -> str:
    """Cloudflare Workers AI 로 삽화 생성(1순위 엔진). 실패 시 예외 없이 빈 문자열."""
    path, error = _cloudflare_generate_image(prompt, idx)
    if not path and error:
        print(f"Cloudflare image 실패: {error}")
    return path


def _nvidia_image_headers(api_key: str) -> dict:
    return {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _extract_nvidia_image_b64(data: dict) -> str:
    """cosmos3-nano(b64_image) / FLUX(artifacts[0].base64) / OpenAI 호환(data[0].b64_json) 응답에서 이미지 추출."""
    b64_data = data.get("b64_image") or ""
    if b64_data:
        return b64_data
    artifacts = data.get("artifacts") or []
    if artifacts:
        art = artifacts[0]
        finish = str(art.get("finishReason") or "").upper()
        # CONTENT_FILTERED(가드레일 차단) 와 ERROR 는 검은 자리표시자 이미지이므로 성공으로 보지 않는다.
        if finish in ("CONTENT_FILTERED", "ERROR"):
            return ""
        return art.get("base64") or ""
    if isinstance(data.get("data"), list) and data["data"]:
        return data["data"][0].get("b64_json") or data["data"][0].get("url", "")
    if data.get("image"):
        return data["image"]
    return ""


def _nvidia_finish_reason(data: dict):
    artifacts = data.get("artifacts") or []
    if artifacts:
        return artifacts[0].get("finishReason")
    return None


def generate_image_from_nvidia(prompt: str, idx: int) -> str:
    """삽화를 생성합니다: Cloudflare Workers AI(flux-1-schnell) 1순위 → NVIDIA Visual GenAI NIM 폴백
    (flux.2-klein-4b → flux-3-image-klein → cosmos3-nano 순).

    Cloudflare 시크릿이 없거나 호출이 실패하면 NVIDIA 체인으로 자연스럽게 넘어갑니다.
    실패해도 예외를 던지지 않고 빈 문자열을 반환해 파이프라인은 이미지 없이 계속 진행합니다.
    마지막 실패 사유는 LAST_IMAGE_ERROR 에 남습니다.
    """
    global LAST_IMAGE_ERROR
    errors = []

    # 1순위: Cloudflare Workers AI (무료·카드 불필요). 시크릿 없으면 조용히 NVIDIA 폴백.
    if cloudflare_image_configured():
        cf_path, cf_error = _cloudflare_generate_image(prompt, idx)
        if cf_path:
            LAST_IMAGE_ERROR = ""
            return cf_path
        if cf_error:
            errors.append(cf_error)
    else:
        print("Cloudflare image: 시크릿 미설정 — NVIDIA 폴백 체인으로 진행")

    strict_prompt = f"{prompt}, {IMAGE_PROMPT_SUFFIX}"

    api_key = _nvidia_api_key()
    if not api_key:
        errors.append("NVIDIA_API_KEY가 설정되지 않았습니다.")
        print("NVIDIA image: NVIDIA_API_KEY 없음")
        LAST_IMAGE_ERROR = " | ".join(errors) or "알 수 없는 오류"
        return ""

    headers = _nvidia_image_headers(api_key)

    for ep in NVIDIA_IMAGE_ENDPOINTS:
        name = ep.get("name") or ep["url"].split("/")[-1]
        try:
            payload = dict(ep["payload"])
            payload["prompt"] = strict_prompt[: ep.get("max_prompt", 9000)]
            print(f"[NVIDIA image] 시도: {name}")
            response = requests.post(ep["url"], headers=headers, json=payload, timeout=180)
            print(f"[NVIDIA image] {name} HTTP {response.status_code}")
            if response.status_code != 200:
                msg = f"{name} HTTP {response.status_code}: {response.text[:200]}"
                errors.append(msg)
                print(f"NVIDIA image 오류 {msg}")
                continue

            data = response.json()
            finish_reason = _nvidia_finish_reason(data)
            b64_data = _extract_nvidia_image_b64(data)
            if finish_reason and str(finish_reason).upper() != "SUCCESS":
                print(f"[NVIDIA image] {name} finishReason={finish_reason!r}")
            if not b64_data:
                reason = f"finishReason={finish_reason!r}" if finish_reason else str(data)[:160]
                msg = f"{name}: 이미지 없음 ({reason})"
                errors.append(msg)
                print(f"NVIDIA image: {msg}")
                continue

            if str(b64_data).startswith("http"):
                img_content = requests.get(b64_data, timeout=60).content
            else:
                img_content = base64.b64decode(b64_data)

            os.makedirs("images", exist_ok=True)
            filename = f"images/generated_{int(time.time())}_{idx}.jpg"
            with open(filename, "wb") as f:
                f.write(img_content)
            print(f"Successfully saved image (NVIDIA/{name}): {filename}")
            LAST_IMAGE_ERROR = ""
            return filename
        except Exception as e:
            msg = f"{name}: {type(e).__name__}: {str(e)[:200]}"
            errors.append(msg)
            print(f"NVIDIA image generation failed for {name}: {e}")
            continue

    LAST_IMAGE_ERROR = " | ".join(errors) or "알 수 없는 오류"
    print("NVIDIA image: 모든 이미지 엔드포인트 실패 — 이미지 없이 진행")
    return ""


def debug_image_endpoints(prompt: str = "a modern construction site at sunrise, photorealistic, no text, no letters") -> list:
    """Cloudflare(1순위) 와 각 NVIDIA 이미지 엔드포인트에 테스트 요청을 보내 HTTP 상태·응답을 돌려줍니다."""
    results = []

    # 1순위 Cloudflare Workers AI 점검
    cf_account_id, cf_token = _cloudflare_credentials()
    cf_url = _cloudflare_image_url(cf_account_id) if cf_account_id else "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/" + CLOUDFLARE_IMAGE_MODEL
    if cf_account_id and cf_token:
        try:
            r = requests.post(
                cf_url,
                headers={
                    "Authorization": f"Bearer {cf_token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json={"prompt": _build_cloudflare_prompt(prompt), "steps": CLOUDFLARE_IMAGE_STEPS},
                timeout=180,
            )
            detail = (getattr(r, "text", "") or "")[:300]
            if r.status_code == 200:
                img_bytes, decode_err = _decode_cloudflare_image(r)
                if img_bytes:
                    detail = f"이미지 생성됨 ({len(img_bytes)} bytes, JPEG/PNG)"
                else:
                    detail = f"이미지 없음 · {decode_err}"
            results.append({"name": "cloudflare flux-1-schnell (1순위)", "url": cf_url, "status": r.status_code, "detail": detail})
        except Exception as e:
            results.append({"name": "cloudflare flux-1-schnell (1순위)", "url": cf_url, "status": 0,
                            "detail": f"{type(e).__name__}: {str(e)[:200]}"})
    else:
        results.append({
            "name": "cloudflare flux-1-schnell (1순위)",
            "url": cf_url,
            "status": 0,
            "detail": "CLOUDFLARE_ACCOUNT_ID/CLOUDFLARE_API_TOKEN 미설정 — NVIDIA 폴백 체인 사용",
        })

    api_key = _nvidia_api_key()
    if not api_key:
        results.append({"name": "-", "url": "-", "status": 0, "detail": "NVIDIA_API_KEY가 설정되지 않았습니다."})
        return results
    headers = _nvidia_image_headers(api_key)
    for ep in NVIDIA_IMAGE_ENDPOINTS:
        name = ep.get("name") or ep["url"].split("/")[-1]
        payload = dict(ep["payload"])
        payload["prompt"] = prompt[: ep.get("max_prompt", 9000)]
        try:
            r = requests.post(ep["url"], headers=headers, json=payload, timeout=180)
            detail = r.text[:300]
            if r.status_code == 200:
                try:
                    j = r.json()
                    has_img = bool(_extract_nvidia_image_b64(j))
                    detail = (
                        f"이미지 {'생성됨' if has_img else '없음'} · finishReason={_nvidia_finish_reason(j)!r}"
                        f" · keys={list(j.keys())} · {detail[:120]}"
                    )
                except Exception:
                    pass
            results.append({"name": name, "url": ep["url"], "status": r.status_code, "detail": detail})
        except Exception as e:
            results.append({"name": name, "url": ep["url"], "status": 0, "detail": f"{type(e).__name__}: {str(e)[:200]}"})

    # cosmos3-nano 라우트 후보 점검 (문서상 경로가 404를 반환할 때를 대비)
    cosmos_candidates = [
        "https://ai.api.nvidia.com/v1/cosmos/nvidia/cosmos3-nano",
        "https://integrate.api.nvidia.com/v1/cosmos/nvidia/cosmos3-nano",
        "https://ai.api.nvidia.com/v1/cosmos/cosmos3-nano",
    ]
    cosmos_payload = {
        "model_mode": "text2image",
        "prompt": prompt[:6000],
        "num_inference_steps": 50,
        "guidance_scale": 4,
        "resolution": "720_16_9",
    }
    for url in cosmos_candidates:
        try:
            r = requests.post(url, headers=headers, json=cosmos_payload, timeout=180)
            results.append({"name": f"cosmos 후보 {url.split('//')[1]}", "url": url, "status": r.status_code,
                            "detail": r.text[:200]})
        except Exception as e:
            results.append({"name": f"cosmos 후보 {url}", "url": url, "status": 0,
                            "detail": f"{type(e).__name__}: {str(e)[:150]}"})

    # 콘텐츠 필터(가드레일) 진단: FLUX 엔드포인트에 프롬프트 변형을 보내 finishReason 비교
    flux_ep = next((e for e in NVIDIA_IMAGE_ENDPOINTS if e.get("kind") == "flux"), None)
    if flux_ep:
        variants = [
            "a modern highway construction site with excavators at golden hour",
            "a modern highway construction site with excavators at golden hour, photorealistic",
            "a modern highway construction site with excavators at golden hour, photorealistic, no text, no letters, no words, no symbols, no signs, no labels",
            "a bridge pier rebar cage being inspected by an engineer in a hard hat",
        ]
        for pv in variants:
            payload = dict(flux_ep["payload"])
            payload["prompt"] = pv[: flux_ep.get("max_prompt", 9000)]
            try:
                r = requests.post(flux_ep["url"], headers=headers, json=payload, timeout=180)
                fr = _nvidia_finish_reason(r.json()) if r.status_code == 200 else None
                results.append({
                    "name": f"프롬프트 시험: {pv[:45]}…",
                    "url": flux_ep["url"],
                    "status": r.status_code,
                    "detail": f"finishReason={fr!r}",
                })
            except Exception as e:
                results.append({"name": f"프롬프트 시험: {pv[:45]}…", "url": flux_ep["url"], "status": 0,
                                "detail": f"{type(e).__name__}: {str(e)[:150]}"})
    return results


# ═════════════════════════════════════════════
#  4단계: NVIDIA NIM 문체 튜닝
# ═════════════════════════════════════════════
def tune_with_mistral(draft: str, topic: str) -> str:
    """NVIDIA NIM을 활용하여 최종 문체 튜닝을 수행합니다. (함수명은 호환을 위해 유지)"""
    return _nvidia_chat(
        [
            {"role": "system", "content": "Role: 너는 20년 경력의 베테랑 토목공학 기술자이자 파워 블로거야. Task: 아래의 초안을 바탕으로, 전문 용어의 정확성은 유지하되 독자들이 읽기 편하도록 '경어체(~해요, ~입니다)'를 섞어 매끄럽게 다듬어줘. Constraint: 문장은 너무 길지 않게 끊어서 작성하고, 기술적인 신뢰감이 느껴지는 문체를 사용해줘." + KOREAN_ONLY_RULE},
            {"role": "user", "content": f"블로그 주제: {topic}\n\n아래 초안을 매끄러운 경어체로 다듬어줘:\n\n{draft}"},
        ],
        temperature=0.4,
        max_tokens=8192,
        retry_on_length=True,
    )



# ═════════════════════════════════════════════
#  5단계 부가: SEO 메타데이터 생성
# ═════════════════════════════════════════════
def generate_seo_metadata(topic: str, final_text: str) -> dict:
    """SEO 태그 5개, 메타 설명, 이미지 Alt Text 3개를 생성합니다 (JSON 파싱 실패 시 폴백)."""
    fallback = {
        "seo_tags": [topic[:10], "건설", "실무", "기술사"],
        "meta_description": f"{topic} — 건설/토목 전문 기술 가이드. 실무자와 수험생을 위한 깊이 있는 분석.",
        "url_slug": re.sub(r'[^a-zA-Z0-9]+', '-', topic)[:50].lower().strip('-'),
        "image_alt_texts": ["관련 이미지"],
    }

    def _valid_seo(obj) -> bool:
        return isinstance(obj, dict) and isinstance(obj.get("seo_tags"), list) and len(obj.get("seo_tags")) > 0

    try:
        parsed = _nvidia_chat_json(
            [
                {"role": "system", "content": """블로그 SEO 전문가입니다. 반드시 아래 JSON 형식으로만 응답하세요.

{
  "seo_tags": ["태그1", "태그2", "태그3", "태그4", "태그5"],
  "meta_description": "150자 내외의 메타 설명문",
  "image_alt_texts": ["이미지1 대체텍스트", "이미지2 대체텍스트", "이미지3 대체텍스트"]
}""" + KOREAN_ONLY_RULE},
                {"role": "user", "content": f"주제: {topic}\n\n본문 요약:\n{final_text[:2000]}\n\n네이버/구글 검색 최적화 태그 5개, 메타 설명문(150자), 이미지 Alt Text 3개를 JSON으로 생성하세요."},
            ],
            temperature=0.5,
            max_tokens=4096,
            validator=_valid_seo,
        )
    except Exception as e:
        print(f"JSON Parsing failed: {e}")
        return fallback

    if not isinstance(parsed, dict):
        return fallback
    if not isinstance(parsed.get("seo_tags"), list) or not parsed.get("seo_tags"):
        parsed["seo_tags"] = fallback["seo_tags"]
    if not parsed.get("meta_description"):
        parsed["meta_description"] = fallback["meta_description"]
    if not isinstance(parsed.get("image_alt_texts"), list) or not parsed.get("image_alt_texts"):
        parsed["image_alt_texts"] = fallback["image_alt_texts"]
    parsed.setdefault("url_slug", fallback["url_slug"])
    return parsed


# ═════════════════════════════════════════════
#  5단계: LiteLLM 문체 튜닝
# ═════════════════════════════════════════════
def tune_with_model(text: str, topic: str, model_key: str) -> str:
    info = TUNING_MODELS[model_key]
    messages = [
        {"role": "system", "content": """전문 에디터입니다. 블로그 최종본의 문체를 윤문하세요.
1. 기술적 정확성 유지, 더 매력적이고 읽기 쉬운 문체로.
2. 구조(서론/본론/결론) 유지, 표현과 흐름 개선.
3. 독자의 관심을 끄는 도입부와 마무리.
4. ## 소제목 형식 유지.
5. HTML 표/리스트가 있으면 그대로 유지.""" + KOREAN_ONLY_RULE},
        {"role": "user", "content": f"주제: {topic}\n\n아래 최종본을 윤문하세요:\n\n{text}"},
    ]
    try:
        return _nvidia_chat(
            messages,
            temperature=0.7,
            max_tokens=8192,
            models=[info["model"].removeprefix("openai/")],
            retry_on_length=True,
        )
    except Exception as e:
        print(f"[NVIDIA] 튜닝 모델 {model_key} 실패 → 기본 폴백 체인 사용: {e}")
        return _nvidia_chat(messages, temperature=0.7, max_tokens=8192, retry_on_length=True)


# ═════════════════════════════════════════════
#  워드 파일 생성 (5단계 전체 포함)
# ═════════════════════════════════════════════
def create_docx(topic, draft, critique, revised, tuned_results, seo_data) -> bytes:
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "맑은 고딕"
    style.font.size = Pt(11)

    title = doc.add_heading(f"📝 {topic}", level=0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph("")

    # 2단계: 초안
    doc.add_heading("━━ 2단계: 초안 (NVIDIA NIM) ━━", level=1)
    doc.add_paragraph(draft)
    doc.add_page_break()

    # 3단계: 비판
    doc.add_heading("━━ 3단계: 기술적 비판 (NVIDIA NIM) ━━", level=1)
    doc.add_paragraph(critique)
    doc.add_page_break()

    # 4단계: 최종 수정본
    doc.add_heading("━━ 4단계: 최종 수정본 (NVIDIA NIM) ━━", level=1)
    doc.add_paragraph(revised)
    doc.add_page_break()

    # 5단계: 튜닝
    for name, text in tuned_results.items():
        doc.add_heading(f"━━ 5단계: 문체 튜닝 ({name}) ━━", level=1)
        doc.add_paragraph(text)
        doc.add_page_break()

    # SEO
    if seo_data:
        doc.add_heading("━━ SEO 메타데이터 ━━", level=1)
        doc.add_paragraph(f"태그: {', '.join(seo_data.get('seo_tags', []))}")
        doc.add_paragraph(f"메타 설명: {seo_data.get('meta_description', '')}")
        doc.add_paragraph("이미지 Alt Text:")
        for alt in seo_data.get("image_alt_texts", []):
            doc.add_paragraph(f"  • {alt}")

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf.getvalue()

def call_llama_for_topics(anchor_text: str, news_text: str) -> dict:
    """
    NVIDIA NIM 오픈 모델로 수험 4개 + 실무 2개, 총 6개 주제 생성.
    반환: {"exam": ["주제1",...], "field": ["주제5","주제6"]}
    """
    import os, json, re

    system_prompt = """Role: 너는 10년 차 건설 전문 파워블로거이자, 현직 토목 전문 공무원이야.
Goal: 제공된 기출문제와 뉴스 데이터를 분석해서, 실무자들이 무조건 클릭할 수밖에 없는 '실무 밀착형' 블로그 주제 6개를 제안해 줘.

규칙:
1. 주제의 구체성: "시공 관리" 같은 추상적 제목 금지. "BIM으로 깎아먹는 공기 10일 단축법"처럼 구체적이어야 함.
2. 클릭 유도 요소: 숫자를 활용(예: 3가지 팁, 5대 공법), 질문형 제목, 혹은 '현직자만 아는' 뉘앙스를 풍길 것.
3. 데이터 융합: 기출문제의 기술적 깊이와 최신 뉴스의 시의성을 섞어서 '지금 바로 필요한 정보'로 만들 것.
4. "exam" 키: 기출 기반 수험 주제 4개 (예: (토목시공기술사) 불합격자만 모르는 '교량 하부 구조' 서술 비법)
5. "field" 키: 뉴스 기반 실무 가이드 주제 2개 (예: (실무가이드) 2026 표준품셈 개정안, 이것 모르면 설계변경 다 틀립니다)
6. 반드시 아래 JSON 형식으로만 응답 (다른 텍스트 금지):

{
  "exam": [
    "(자격증명) 구체적이고 매력적인 제목 1",
    "(자격증명) 구체적이고 매력적인 제목 2",
    "(자격증명) 구체적이고 매력적인 제목 3",
    "(자격증명) 구체적이고 매력적인 제목 4"
  ],
  "field": [
    "(실무가이드) 구체적이고 매력적인 제목 5",
    "(실무가이드) 구체적이고 매력적인 제목 6"
  ]
}""" + KOREAN_ONLY_RULE

    user_prompt = f"""【기출문제 데이터】\n{anchor_text[:6000]}\n\n【최신 실무 뉴스 헤드라인】\n{news_text[:2000]}\n\n위 데이터를 종합해서 수험 주제 4개 + 실무 주제 2개를 JSON으로 응답하세요."""

    def _valid_topics(obj) -> bool:
        if not isinstance(obj, dict):
            return False
        exam = obj.get("exam", [])
        field = obj.get("field", [])
        if not isinstance(exam, list) or not isinstance(field, list):
            return False
        return any(isinstance(x, str) and x.strip() for x in exam + field)

    try:
        parsed = _nvidia_chat_json(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.8,
            max_tokens=8192,
            validator=_valid_topics,
        )
    except Exception as e:
        print(f"Error in call_llama_for_topics: {e}")
        parsed = {"exam": [], "field": [], "_error": str(e)[:500]}

    if not isinstance(parsed, dict):
        parsed = {"exam": [], "field": [], "_error": "LLM 응답이 JSON 객체가 아닙니다."}

    # 정규화: 문자열만 남기고 개수 제한 (수험 4 + 실무 2)
    exam = [str(x).strip() for x in parsed.get("exam", []) if isinstance(x, str) and x.strip()]
    field = [str(x).strip() for x in parsed.get("field", []) if isinstance(x, str) and x.strip()]
    parsed["exam"] = exam[:4]
    parsed["field"] = field[:2]
    if not parsed["exam"] and not parsed["field"] and "_error" not in parsed:
        parsed["_error"] = "유효한 주제가 없습니다."
    return parsed


# ═════════════════════════════════════════════
#  과거 UI 조각(app_top.py / app_bottom.py) 호환용 별칭 — 전부 NVIDIA NIM 호출
# ═════════════════════════════════════════════
critique_with_gemini = critique_with_qwen
critique_with_llama = critique_with_mistral_small
revise_draft = revise_with_deepseek
revise_with_llama = revise_with_deepseek
