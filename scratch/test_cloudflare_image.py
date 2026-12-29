"""Cloudflare Workers AI(flux-1-schnell) 이미지 1순위 + NVIDIA 폴백 모의 테스트.

litellm/docx 가 없는 로컬 환경에서도 돌도록 sys.modules 에 스텁을 넣은 뒤
pipeline.requests.post 를 시나리오별 가짜 함수로 바꿔 검증합니다.
실행: python3 scratch/test_cloudflare_image.py
"""
import base64
import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ── 의존 모듈 스텁 ──
_litellm = types.ModuleType("litellm")
_litellm.completion = lambda **kwargs: None
sys.modules.setdefault("litellm", _litellm)

_docx = types.ModuleType("docx")
_docx.Document = object
_docx_shared = types.ModuleType("docx.shared")
_docx_shared.Pt = lambda x: x
_docx_enum = types.ModuleType("docx.enum")
_docx_enum_text = types.ModuleType("docx.enum.text")
_docx_enum_text.WD_ALIGN_PARAGRAPH = object
sys.modules.setdefault("docx", _docx)
sys.modules.setdefault("docx.shared", _docx_shared)
sys.modules.setdefault("docx.enum", _docx_enum)
sys.modules.setdefault("docx.enum.text", _docx_enum_text)

_dotenv = types.ModuleType("dotenv")
_dotenv.load_dotenv = lambda *a, **k: None
sys.modules.setdefault("dotenv", _dotenv)

os.environ["NVIDIA_API_KEY"] = "nvapi-test-key"
os.environ.pop("CLOUDFLARE_ACCOUNT_ID", None)
os.environ.pop("CLOUDFLARE_API_TOKEN", None)

import pipeline  # noqa: E402

# ── 샘플 이미지 바이트 ──
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"0" * 32 + b"\xff\xd9"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"P" * 32

CF_URL_PREFIX = "https://api.cloudflare.com/client/v4/accounts/"
NV_URL_PREFIX = "https://ai.api.nvidia.com/"


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b"", headers=None, text=None):
        self.status_code = status_code
        self._json = json_data
        if json_data is not None and not content:
            content = json.dumps(json_data).encode("utf-8")
            if headers is None:
                headers = {"Content-Type": "application/json"}
        self.content = content
        self.headers = headers or {}
        self.text = text if text is not None else self.content.decode("utf-8", "ignore")

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


def cf_json_ok(img_bytes=JPEG_BYTES):
    return FakeResponse(200, {"success": True, "result": {"image": base64.b64encode(img_bytes).decode()}})


def nv_flux_ok(img_bytes=JPEG_BYTES):
    return FakeResponse(200, {"artifacts": [{"base64": base64.b64encode(img_bytes).decode(), "finishReason": "SUCCESS"}]})


failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name} {detail}")
        failures.append(name)


def set_cf_env(account="acc-test-123", token="cf-test-token"):
    os.environ["CLOUDFLARE_ACCOUNT_ID"] = account
    os.environ["CLOUDFLARE_API_TOKEN"] = token


def clear_cf_env():
    os.environ.pop("CLOUDFLARE_ACCOUNT_ID", None)
    os.environ.pop("CLOUDFLARE_API_TOKEN", None)


class WorkDir:
    """images/ 가 임시 폴더에 생기도록 작업 디렉터리를 바꿔 줍니다."""

    def __enter__(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        return Path(self.tmp.name)

    def __exit__(self, *a):
        os.chdir(self.old)
        self.tmp.cleanup()


# ── 1. Cloudflare JSON base64 성공 → 저장, NVIDIA 미호출, 요청 규격 확인 ──
set_cf_env()
calls = []


def post_cf_json(url, headers=None, json=None, timeout=None):
    calls.append({"url": url, "headers": headers, "json": json})
    return cf_json_ok()


pipeline.requests.post = post_cf_json
with WorkDir() as wd:
    path = pipeline.generate_image_from_nvidia("a concrete bridge pier at sunset", 0)
    saved = Path(path).read_bytes() if path else b""
check("Cloudflare JSON base64 성공 → 파일 저장", bool(path) and saved == JPEG_BYTES, f"{path} {len(saved)}")
check("요청 URL 규격", calls and calls[0]["url"] == CF_URL_PREFIX + "acc-test-123/ai/run/@cf/black-forest-labs/flux-1-schnell", str(calls[:1]))
check("Authorization Bearer 헤더", calls and calls[0]["headers"].get("Authorization") == "Bearer cf-test-token")
check("payload: steps=4 + strict prompt", calls and calls[0]["json"].get("steps") == 4 and "no text" in calls[0]["json"].get("prompt", "") and "no letters" in calls[0]["json"].get("prompt", ""), str(calls[:1]))
check("Cloudflare 성공 시 NVIDIA 미호출", all(CF_URL_PREFIX in c["url"] for c in calls) and pipeline.get_last_image_error() == "")


# ── 1b. data URI 접두사가 붙은 base64 응답 ──
def post_cf_datauri(url, headers=None, json=None, timeout=None):
    return FakeResponse(200, {"success": True, "result": {"image": "data:image/jpeg;base64," + base64.b64encode(JPEG_BYTES).decode()}})


pipeline.requests.post = post_cf_datauri
with WorkDir() as wd:
    path = pipeline.generate_image_from_nvidia("rebar cage inspection", 1)
    saved = Path(path).read_bytes() if path else b""
check("Cloudflare data URI base64 응답도 저장", bool(path) and saved == JPEG_BYTES, str(path))


# ── 2. Cloudflare raw 이미지 바이트 응답 ──
def post_cf_raw(url, headers=None, json=None, timeout=None):
    return FakeResponse(200, None, PNG_BYTES, {"Content-Type": "image/png"})


pipeline.requests.post = post_cf_raw
with WorkDir() as wd:
    path = pipeline.generate_image_from_nvidia("tower crane skyline", 2)
    saved = Path(path).read_bytes() if path else b""
check("Cloudflare raw image/png 응답 저장", bool(path) and saved == PNG_BYTES, str(path))


# ── 3. Cloudflare 시크릿 미설정 → NVIDIA 폴백 성공 ──
clear_cf_env()
nv_calls = []


def post_cf_unset_nv(url, headers=None, json=None, timeout=None):
    nv_calls.append(url)
    if NV_URL_PREFIX in url:
        return nv_flux_ok()
    return FakeResponse(500, {"success": False})


pipeline.requests.post = post_cf_unset_nv
with WorkDir() as wd:
    path = pipeline.generate_image_from_nvidia("asphalt paving crew", 3)
    saved = Path(path).read_bytes() if path else b""
check("Cloudflare 미설정 → NVIDIA 체인 호출로 성공", bool(path) and saved == JPEG_BYTES and nv_calls and all(NV_URL_PREFIX in u for u in nv_calls), str(nv_calls))
check("미설정 시 LAST_IMAGE_ERROR 비움", pipeline.get_last_image_error() == "")


# ── 4. Cloudflare 오류(401/429/500) → NVIDIA 폴백 성공 (각각) ──
for status in (401, 429, 500):
    set_cf_env()
    seq = []

    def post_cf_err(url, headers=None, json=None, timeout=None, status=status, seq=seq):
        seq.append("cf" if CF_URL_PREFIX in url else "nv")
        if CF_URL_PREFIX in url:
            return FakeResponse(status, {"success": False, "errors": [{"message": f"err{status}"}]}, text=f'{{"error":"{status}"}}')
        return nv_flux_ok()

    pipeline.requests.post = post_cf_err
    with WorkDir() as wd:
        path = pipeline.generate_image_from_nvidia("steel girder erection", 4)
    check(f"Cloudflare HTTP {status} → NVIDIA 폴백 성공", bool(path) and seq[:2] == ["cf", "nv"] and pipeline.get_last_image_error() == "", str(seq[:3]))


# ── 5. Cloudflare success=false JSON → NVIDIA 폴백 ──
set_cf_env()
seq = []


def post_cf_success_false(url, headers=None, json=None, timeout=None):
    seq.append("cf" if CF_URL_PREFIX in url else "nv")
    if CF_URL_PREFIX in url:
        return FakeResponse(200, {"success": False, "errors": [{"code": 5006, "message": "out of neurons"}]})
    return nv_flux_ok()


pipeline.requests.post = post_cf_success_false
with WorkDir() as wd:
    path = pipeline.generate_image_from_nvidia("tunnel boring machine", 5)
check("Cloudflare success=false → NVIDIA 폴백", bool(path) and seq[:2] == ["cf", "nv"], str(seq[:3]))


# ── 6. Cloudflare 실패 + NVIDIA 전부 실패 → 빈 문자열 + 오류에 양쪽 기록 ──
set_cf_env()
all_urls = []


def post_all_fail(url, headers=None, json=None, timeout=None):
    all_urls.append(url)
    if CF_URL_PREFIX in url:
        return FakeResponse(429, {"success": False}, text="429 rate limited")
    if "cosmos" in url or "flux" in url:
        return FakeResponse(200, {"artifacts": [{"finishReason": "CONTENT_FILTERED", "base64": ""}]})
    return FakeResponse(500, None, b"err", {"Content-Type": "text/plain"}, text="500")


pipeline.requests.post = post_all_fail
with WorkDir() as wd:
    path = pipeline.generate_image_from_nvidia("hard hat engineer", 6)
err = pipeline.get_last_image_error()
check("전부 실패 시 빈 문자열 반환", path == "")
check("LAST_IMAGE_ERROR 에 cloudflare·NVIDIA 오류 모두 포함", "cloudflare HTTP 429" in err and ("이미지 없음" in err or "HTTP 500" in err or "finishReason" in err), err[:300])


# ── 7. 둘 다 미설정 → 빈 문자열, NVIDIA_API_KEY 오류 ──
clear_cf_env()
_old_key_fn = pipeline._nvidia_api_key
pipeline._nvidia_api_key = lambda: ""
with WorkDir() as wd:
    path = pipeline.generate_image_from_nvidia("piling rig", 7)
pipeline._nvidia_api_key = _old_key_fn
check("둘 다 미설정 → 이미지 없이 진행", path == "" and "NVIDIA_API_KEY가 설정되지 않았습니다." in pipeline.get_last_image_error(), pipeline.get_last_image_error())


# ── 8. Streamlit Secrets 폴백 (환경변수 없이 st.secrets 로만 설정) ──
clear_cf_env()
st_stub = types.ModuleType("streamlit")
st_stub.secrets = {"CLOUDFLARE_ACCOUNT_ID": "acc-secret-9", "CLOUDFLARE_API_TOKEN": "cf-secret-tok"}
_old_st = sys.modules.get("streamlit")
sys.modules["streamlit"] = st_stub
seen = []


def post_cf_secret(url, headers=None, json=None, timeout=None):
    seen.append((url, headers))
    return cf_json_ok()


pipeline.requests.post = post_cf_secret
with WorkDir() as wd:
    path = pipeline.generate_image_from_nvidia("drone survey of earthwork", 8)
if _old_st is None:
    sys.modules.pop("streamlit", None)
else:
    sys.modules["streamlit"] = _old_st
check("st.secrets 만으로 Cloudflare 인증 동작", bool(path) and seen and "acc-secret-9" in seen[0][0] and seen[0][1].get("Authorization") == "Bearer cf-secret-tok", str(seen[:1]))


# ── 9. 프롬프트 2048자 제한 ──
set_cf_env()
captured = {}


def post_cf_capture(url, headers=None, json=None, timeout=None):
    captured.update(json or {})
    return cf_json_ok()


pipeline.requests.post = post_cf_capture
with WorkDir() as wd:
    pipeline.generate_image_from_nvidia("bridge construction " * 300, 9)
check("prompt 2048자 이하로 절단", captured.get("prompt") and len(captured["prompt"]) <= 2048 and captured["prompt"].endswith("clean composition"), f"len={len(captured.get('prompt', ''))}")
check("cloudflare_image_configured() True", pipeline.cloudflare_image_configured() is True)


# ── 10. debug_image_endpoints: Cloudflare 항목 포함 ──
clear_cf_env()
pipeline.requests.post = post_cf_unset_nv
dbg = pipeline.debug_image_endpoints()
check("디버그: Cloudflare 미설정 표시", dbg and "cloudflare" in dbg[0]["name"] and dbg[0]["status"] == 0 and "미설정" in dbg[0]["detail"], str(dbg[:1]))
set_cf_env()
pipeline.requests.post = post_cf_json
dbg2 = pipeline.debug_image_endpoints()
check("디버그: Cloudflare 설정 시 HTTP 200 + 이미지 생성됨", dbg2 and dbg2[0]["status"] == 200 and "이미지 생성됨" in dbg2[0]["detail"], str(dbg2[:1]))

clear_cf_env()
print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("ALL TESTS PASSED")
