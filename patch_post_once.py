"""일회성 스크립트: 이미 발행된 글의 한자/영어 혼입·마크다운 제목 잔여물을 Blogger API로 교정합니다.

post_patch_request.json 의 치환 목록을 현재 글 본문에 적용한 뒤 posts.patch 로 저장합니다.
"""
import os
import re
import sys
import json
import base64
import pickle

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build


def load_creds():
    token_b64 = os.getenv("GOOGLE_TOKEN_PICKLE_BASE64", "")
    if not token_b64:
        raise RuntimeError("GOOGLE_TOKEN_PICKLE_BASE64 가 없습니다.")
    creds = pickle.loads(base64.b64decode(token_b64))
    if creds and creds.expired and creds.refresh_token:
        print("[patch] 만료된 토큰 갱신 중...")
        creds.refresh(Request())
    return creds


def main():
    with open("post_patch_request.json", encoding="utf-8") as f:
        req = json.load(f)
    blog_id = re.search(r"(\d+)", os.getenv("BLOGGER_BLOG_ID", "")).group(1)
    post_id = req["post_id"]

    service = build("blogger", "v3", credentials=load_creds())
    post = service.posts().get(blogId=blog_id, postId=post_id).execute()
    content = post.get("content", "")
    print(f"[patch] post_id={post_id} title={post.get('title')!r} chars={len(content)}")

    applied_any = False
    not_found = 0
    for item in req["replacements"]:
        find, repl = item["find"], item["replace"]
        n = content.count(find)
        print(f"[patch] count={n} find={find[:70]!r}")
        if n == 0:
            not_found += 1
            continue
        content = content.replace(find, repl)
        applied_any = True

    if not applied_any:
        remaining_hanzi = re.findall(r"[\u4e00-\u9fff]+", content)
        if not remaining_hanzi:
            print("[patch] 이미 교정된 글입니다 — 변경 없이 종료합니다.")
            return
    if not_found and applied_any:
        print(f"[patch] ERROR: 대상 문자열 {not_found}건을 찾지 못했습니다.")
        sys.exit(1)

    remaining_hanzi = re.findall(r"[\u4e00-\u9fff]+", content)
    remaining_mixed = re.findall(r"[A-Za-z]{3,}(?=[가-힣])|(?<=[가-힣])[A-Za-z]{3,}", content)
    print(f"[patch] after: hanzi={remaining_hanzi} mixed_latin={remaining_mixed}")
    if remaining_hanzi:
        print("[patch] ERROR: 한자가 남아 있습니다.")
        sys.exit(1)

    result = service.posts().patch(
        blogId=blog_id, postId=post_id, body={"content": content}
    ).execute()
    print(f"[patch] DONE id={result.get('id')} url={result.get('url')} updated={result.get('updated')}")


if __name__ == "__main__":
    main()
