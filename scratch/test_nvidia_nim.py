"""
NVIDIA NIM 오픈 무료 모델 스모크 테스트 (텍스트 + 이미지).
실행: 프로젝트 루트에서  python scratch/test_nvidia_nim.py
필요: NVIDIA_API_KEY (환경변수 또는 .env)
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

load_dotenv(override=True)

from pipeline import (
    NVIDIA_TEXT_MODELS, NVIDIA_IMAGE_ENDPOINTS,
    _nvidia_api_key, _nvidia_chat, generate_image_from_nvidia,
)


def main() -> int:
    if not _nvidia_api_key():
        print("FAIL: NVIDIA_API_KEY가 환경변수/.env에 없습니다.")
        return 1

    print("== 1) 텍스트 모델 폴백 체인 호출 ==")
    try:
        out = _nvidia_chat(
            [{"role": "user", "content": "한 문장으로 '안녕하세요'라고만 답하세요."}],
            temperature=0.2, max_tokens=256,
        )
        print("OK:", out[:100].replace("\n", " "))
    except Exception as e:
        print("FAIL:", e)
        return 1

    print("\n== 2) 모델별 개별 확인 ==")
    from litellm import completion
    for m in NVIDIA_TEXT_MODELS:
        try:
            r = completion(
                model=f"openai/{m}", api_base="https://integrate.api.nvidia.com/v1",
                api_key=_nvidia_api_key(),
                messages=[{"role": "user", "content": "ping"}],
                temperature=0, max_tokens=16, timeout=60,
            )
            print(f"  {m}: HTTP OK — {(r.choices[0].message.content or '')[:40]!r}")
        except Exception as e:
            print(f"  {m}: FAIL — {type(e).__name__}: {str(e)[:120]}")

    print("\n== 3) 이미지 엔드포인트 ==")
    for ep in NVIDIA_IMAGE_ENDPOINTS:
        import requests
        try:
            resp = requests.post(
                ep["url"],
                headers={"Authorization": f"Bearer {_nvidia_api_key()}", "Accept": "application/json"},
                json={**ep["payload"], "prompt": "a modern construction site at sunrise, photorealistic, no text"},
                timeout=120,
            )
            print(f"  {ep['url'].split('/')[-1]}: HTTP {resp.status_code} {resp.text[:120]!r}")
        except Exception as e:
            print(f"  {ep['url'].split('/')[-1]}: FAIL {e}")

    path = generate_image_from_nvidia("a modern construction site at sunrise", 0)
    print("generate_image_from_nvidia ->", path or "(빈 문자열: 이미지 없이 진행)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
