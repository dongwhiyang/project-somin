"""NVIDIA NIM 모델 정리·타임아웃 방어 로직 모의 테스트.

litellm/docx 가 없는 로컬 환경에서도 돌도록 sys.modules 에 스텁을 넣은 뒤
pipeline.completion 을 시나리오별 가짜 함수로 바꿔 검증합니다.
실행: python3 scratch/test_nvidia_resilience.py
"""
import os
import sys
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

import pipeline  # noqa: E402

pipeline.NVIDIA_RETRY_BACKOFF = 0

# ── 가짜 응답 객체 ──
class _Msg:
    def __init__(self, content, reasoning=""):
        self.content = content
        self.reasoning_content = reasoning


class _Choice:
    def __init__(self, content, finish_reason, reasoning=""):
        self.message = _Msg(content, reasoning)
        self.finish_reason = finish_reason


class _Resp:
    def __init__(self, content, finish_reason, reasoning=""):
        self.choices = [_Choice(content, finish_reason, reasoning)]


class FakeTimeout(Exception):
    pass


class FakeNotFound(Exception):
    pass


FakeTimeout.__name__ = "Timeout"
FakeNotFound.__name__ = "NotFoundError"


def _reset():
    pipeline._DEAD_MODELS.clear()
    pipeline._WORKING_TEXT_MODEL = ""
    pipeline.LAST_LLM_ERROR = ""


failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name} {detail}")
        failures.append(name)


# ── 1. 404 모델 제거 확인 ──
_reset()
for lst in (pipeline.NVIDIA_TEXT_MODELS, pipeline.NVIDIA_JSON_MODELS):
    check(
        "404 모델 제거 (nemotron-3-ultra/gemma-3-12b-it)",
        "nvidia/nemotron-3-ultra-550b-a55b" not in lst and "google/gemma-3-12b-it" not in lst,
        str(lst),
    )
check("qwen이 1순위", pipeline.NVIDIA_TEXT_MODELS[0] == "qwen/qwen4-35b-a3b")
check("JSON 1순위도 qwen", pipeline.NVIDIA_JSON_MODELS[0] == "qwen/qwen4-35b-a3b")


# ── 2. 타임아웃 → 백오프 재시도 → 성공 ──
_reset()
calls = []


def fake_timeout_then_ok(**kwargs):
    calls.append(kwargs)
    if len(calls) == 1:
        raise FakeTimeout("litellm.Timeout: APITimeoutError - Request timed out.")
    return _Resp("정상 응답", "stop")


pipeline.completion = fake_timeout_then_ok
out = pipeline._nvidia_chat([{"role": "user", "content": "hi"}], max_tokens=100)
check("타임아웃 1회 후 같은 모델 재시도로 성공", out == "정상 응답" and len(calls) == 2, f"{calls}")

# 추론 억제 파라미터가 전달되는지
check(
    "사고 억제 파라미터(enable_thinking=false) 전달 + num_retries=0",
    calls[0].get("extra_body", {}).get("chat_template_kwargs", {}).get("enable_thinking") is False
    and calls[0].get("num_retries") == 0,
    str(calls[0]),
)


# ── 3. 400(사고 억제 파라미터 거부) → 파라미터 없이 재시도 성공 ──
_reset()
seen = []


class FakeBadRequest(Exception):
    pass


FakeBadRequest.__name__ = "BadRequestError"


def fake_reject_extra_body(**kwargs):
    seen.append("extra_body" in kwargs)
    if "extra_body" in kwargs:
        raise FakeBadRequest("litellm.BadRequestError: Error code: 400 - unknown field chat_template_kwargs")
    return _Resp("파라미터 없이 성공", "stop")


pipeline.completion = fake_reject_extra_body
out = pipeline._nvidia_chat([{"role": "user", "content": "hi"}], max_tokens=100)
check("400이면 extra_body 빼고 재시도", out == "파라미터 없이 성공" and seen == [True, False], str(seen))


# ── 4. 404 모델은 즉시 건너뛰고 _DEAD_MODELS 에 기억 ──
_reset()
order = []


def fake_404_then_ok(**kwargs):
    m = kwargs["model"].removeprefix("openai/")
    order.append(m)
    if m == "qwen/qwen4-35b-a3b":
        raise FakeNotFound("litellm.NotFoundError: Error code: 404")
    return _Resp("대체 모델 응답", "stop")


pipeline.completion = fake_404_then_ok
out = pipeline._nvidia_chat([{"role": "user", "content": "hi"}], max_tokens=100)
check(
    "404 → 다음 모델로 폴백 + 죽은 모델 기억",
    out == "대체 모델 응답" and "qwen/qwen4-35b-a3b" in pipeline._DEAD_MODELS and order.count("qwen/qwen4-35b-a3b") == 1,
    str(order),
)
# 두 번째 호출에서는 qwen 을 아예 시도하지 않아야 함
order.clear()
out2 = pipeline._nvidia_chat([{"role": "user", "content": "hi"}], max_tokens=100)
check("죽은 모델은 다음 호출에서 즉시 제외", "qwen/qwen4-35b-a3b" not in order and out2 == "대체 모델 응답", str(order))


# ── 5. 빈 응답(finish_reason=length, reasoning 폭주) → max_tokens 2배 재시도 ──
_reset()
seen_max = []


def fake_empty_then_ok(**kwargs):
    seen_max.append(kwargs["max_tokens"])
    if len(seen_max) == 1:
        return _Resp("", "length", reasoning="가" * 17000)
    return _Resp("두 번째 시도 성공", "stop")


pipeline.completion = fake_empty_then_ok
out = pipeline._nvidia_chat([{"role": "user", "content": "hi"}], max_tokens=8192)
check(
    "빈 응답 length → max_tokens 2배로 재시도",
    out == "두 번째 시도 성공" and seen_max == [8192, 16384],
    str(seen_max),
)


# ── 6. 잘린 응답(length) → max_tokens 키워 같은 모델 재시도 후 성공 ──
_reset()
seen_max = []


def fake_truncated_then_ok(**kwargs):
    seen_max.append(kwargs["max_tokens"])
    if kwargs["max_tokens"] == 8192:
        return _Resp("잘린 본문" * 100, "length", reasoning="가" * 10000)
    return _Resp("완전한 본문", "stop")


pipeline.completion = fake_truncated_then_ok
out = pipeline._nvidia_chat([{"role": "user", "content": "hi"}], max_tokens=8192, retry_on_length=True)
check(
    "잘림(length) → max_tokens 키워 같은 모델 재시도 후 성공",
    out == "완전한 본문" and seen_max == [8192, 16384],
    str(seen_max),
)


# ── 7. 전부 실패 → RuntimeError에 시도별 오류 포함 ──
_reset()
pipeline.completion = lambda **kwargs: (_ for _ in ()).throw(FakeTimeout("timed out"))
raised = None
try:
    pipeline._nvidia_chat([{"role": "user", "content": "hi"}], max_tokens=100)
except RuntimeError as e:
    raised = str(e)
check("전부 실패 시 RuntimeError", raised is not None and "NVIDIA NIM 텍스트 호출 실패" in raised, str(raised))


# ── 8. JSON 호출: 잘린 JSON 복구본 폴백 ──
_reset()


def fake_json_truncated(**kwargs):
    return _Resp('{"exam": ["주제1", "주제2"], "field": ["주제3"', "length")


pipeline.completion = fake_json_truncated
obj = pipeline._nvidia_chat_json(
    [{"role": "user", "content": "hi"}],
    max_tokens=8192,
    validator=lambda o: isinstance(o.get("exam"), list),
)
check("JSON 잘림 → 복구본 사용", obj.get("exam") == ["주제1", "주제2"], str(obj))


# ── 9. JSON 호출: 404 모델 건너뛰고 정상 JSON 반환 ──
_reset()


def fake_json_404(**kwargs):
    m = kwargs["model"].removeprefix("openai/")
    if m == "qwen/qwen4-35b-a3b":
        raise FakeNotFound("litellm.NotFoundError: Error code: 404")
    return _Resp('{"seo_tags": ["건설", "토목"]}', "stop")


pipeline.completion = fake_json_404
obj = pipeline._nvidia_chat_json(
    [{"role": "user", "content": "hi"}],
    max_tokens=1000,
    validator=lambda o: isinstance(o.get("seo_tags"), list),
)
check("JSON 호출도 404 모델 폴백", obj.get("seo_tags") == ["건설", "토목"] and "qwen/qwen4-35b-a3b" in pipeline._DEAD_MODELS)


# ── 10. run_cross_critique: 한쪽만 성공 / 모두 실패 ──
_reset()


def ok_critique(draft, topic):
    return "비판 내용"


def fail_critique(draft, topic):
    raise RuntimeError("전부 실패")


pipeline.critique_with_qwen = ok_critique
pipeline.critique_with_mistral_small = fail_critique
r = pipeline.run_cross_critique("초안", "주제")
check(
    "교차 비판 한쪽 실패 → 성공한 비판만 사용",
    r["tech_ok"] and not r["style_ok"] and "비판 내용" in r["combined"] and len(r["errors"]) == 1,
    str(r),
)

pipeline.critique_with_qwen = fail_critique
r2 = pipeline.run_cross_critique("초안", "주제")
check("교차 비판 모두 실패 → 예외 없이 combined 빈 문자열", r2["combined"] == "" and len(r2["errors"]) == 2, str(r2))


# ── 11. 품질 가드 ──
check("품질 가드: 빈 본문 발행 불가", not pipeline.is_publishable_text(""))
check("품질 가드: 짧은 본문 발행 불가", not pipeline.is_publishable_text("짧음"))
check("품질 가드: 충분한 본문 발행 가능", pipeline.is_publishable_text("가" * 300))


print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("ALL TESTS PASSED")
