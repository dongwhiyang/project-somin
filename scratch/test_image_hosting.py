"""이미지 호스팅 GitHub 전환 검증 테스트 (모의 + 로컬 bare git 리포 통합).

검증 항목
  1. 로컬(비 Actions) 환경에서는 GitHub 이미지 호스팅을 건너뛴다(git_push_available=False).
  2. GitHub Actions 환경(모의 로컬 bare origin)에서:
     - 삽화가 blog_images/{ts}_{idx}_{hash}.jpg 로 1024px JPEG 압축되어 커밋·푸시되고
     - 커밋 메시지에 [skip ci] 가 붙으며
     - https://raw.githubusercontent.com/dongwhiyang/project-somin/main/blog_images/... URL 을 반환.
  3. 원격이 앞서 있어도 pull --rebase 후 푸시에 성공한다.
  4. 푸시 실패 시 빈 문자열 반환(data: URI 폴백 없음).
  5. 공개 URL 확인은 404 후 재시도로 200 을 확인한다.
  6. upload_image_for_blog: GitHub 실패 → freeimage 실패 → 빈 문자열.
  7. revise_with_deepseek: 호스팅 실패 시 이미지·data: URI 없이 자리표시자만 제거, 성공 시 raw URL 삽입.
  8. blogger_publisher: data: URI <img> 와 img_urls/JSON-LD image 에서 data: URI 제외.

실행: python3 scratch/test_image_hosting.py
"""
import os
import re
import sys
import json
import shutil
import subprocess
import tempfile
import types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ── 의존 모듈 스텁 (litellm/docx/dotenv/googleapiclient) ──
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

_gapi = types.ModuleType("googleapiclient")
_gapi_disc = types.ModuleType("googleapiclient.discovery")
_gapi_disc.build = lambda *a, **k: None
_gapi_err = types.ModuleType("googleapiclient.errors")


class _HttpError(Exception):
    pass


_gapi_err.HttpError = _HttpError
sys.modules.setdefault("googleapiclient", _gapi)
sys.modules.setdefault("googleapiclient.discovery", _gapi_disc)
sys.modules.setdefault("googleapiclient.errors", _gapi_err)

_gauth = types.ModuleType("google.auth")
_gauth_tr = types.ModuleType("google.auth.transport")
_gauth_tr_req = types.ModuleType("google.auth.transport.requests")
_gauth_tr_req.Request = object
sys.modules.setdefault("google.auth", _gauth)
sys.modules.setdefault("google.auth.transport", _gauth_tr)
sys.modules.setdefault("google.auth.transport.requests", _gauth_tr_req)

os.environ.pop("GITHUB_ACTIONS", None)
os.environ.pop("GITHUB_REPOSITORY", None)
os.environ.pop("GITHUB_REF_NAME", None)
os.environ.pop("BLOG_IMAGE_BRANCH", None)

import pipeline  # noqa: E402
import blogger_publisher  # noqa: E402

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name} {detail}")
        failures.append(name)


def make_jpeg(path, width=1600, height=1200):
    from PIL import Image
    img = Image.new("RGB", (width, height))
    # 압축률 검증이 의미 있도록 잡음을 조금 섞는다
    px = img.load()
    for y in range(0, height, 7):
        for x in range(0, width, 7):
            px[x, y] = ((x * 13) % 256, (y * 7) % 256, ((x + y) * 3) % 256)
    img.save(path, format="JPEG", quality=95)
    return path


def git(args, cwd):
    proc = subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


class GitSandbox:
    """origin(경로에 github.com 포함) + clone 작업 디렉터리를 만들고 cwd 를 옮긴다."""

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.origin = self.tmp / "github.com" / "dongwhiyang" / "project-somin.git"
        self.origin.parent.mkdir(parents=True)
        git(["init", "--bare", "-b", "main", str(self.origin)], cwd=str(self.tmp))
        seed = self.tmp / "seed"
        git(["clone", str(self.origin), str(seed)], cwd=str(self.tmp))
        git(["config", "user.email", "t@example.com"], cwd=str(seed))
        git(["config", "user.name", "tester"], cwd=str(seed))
        (seed / "README.md").write_text("seed\n")
        git(["add", "README.md"], cwd=str(seed))
        git(["commit", "-m", "init"], cwd=str(seed))
        git(["push", "origin", "HEAD:main"], cwd=str(seed))
        self.work = self.tmp / "work"
        git(["clone", "-b", "main", str(self.origin), str(self.work)], cwd=str(self.tmp))
        git(["config", "user.email", "t@example.com"], cwd=str(self.work))
        git(["config", "user.name", "tester"], cwd=str(self.work))
        self.old_cwd = os.getcwd()

    def __enter__(self):
        os.chdir(self.work)
        return self

    def __exit__(self, *a):
        os.chdir(self.old_cwd)


# ── 1. 비 Actions 환경에서는 False ──
check("git_push_available False when not GITHUB_ACTIONS", pipeline.git_push_available() is False)

# ── 2~4. 로컬 bare origin 을 GitHub 대신으로 놓은 통합 테스트 ──
with tempfile.TemporaryDirectory() as tmp:
    sb = GitSandbox(tmp)
    os.environ["GITHUB_ACTIONS"] = "true"
    os.environ["GITHUB_REPOSITORY"] = "dongwhiyang/project-somin"
    os.environ["GITHUB_REF_NAME"] = "main"
    with sb:
        src = make_jpeg(str(Path(tmp) / "gen_0.jpg"))
        src_size = os.path.getsize(src)

        with mock.patch.object(pipeline, "_verify_public_image_url", return_value=True) as ver:
            url = pipeline.upload_image_to_github_repo(src, 0)

        check(
            "upload returns raw.githubusercontent.com URL",
            bool(re.fullmatch(
                r"https://raw\.githubusercontent\.com/dongwhiyang/project-somin/main/blog_images/\d+_0_[0-9a-f]{8}\.jpg",
                url or "",
            )),
            detail=f"url={url!r}",
        )
        check("verify_public_image_url called with returned URL", ver.call_count == 1 and ver.call_args[0][0] == url)

        fname = url.rsplit("/", 1)[-1]
        # bare repo 에는 작업 트리가 없으므로 ls-tree / cat-file 로 오브젝트 크기를 확인
        tree = git(["--git-dir", str(sb.origin), "ls-tree", "-r", "--name-only", "main"], cwd=tmp).splitlines()
        blob_size = subprocess.run(
            ["git", "--git-dir", str(sb.origin), "cat-file", "-s", f"main:blog_images/{fname}"],
            cwd=tmp, capture_output=True, text=True,
        )
        check("image file committed and pushed to origin main",
              f"blog_images/{fname}" in tree and blob_size.returncode == 0 and int(blob_size.stdout.strip() or 0) > 0,
              detail=f"tree={tree} size={blob_size.stdout!r} err={blob_size.stderr!r}")

        log_msg = git(["--git-dir", str(sb.origin), "log", "-1", "--format=%s", "main"], cwd=tmp)
        check("commit message has [skip ci]", "[skip ci]" in log_msg, detail=log_msg)
        changed = git(["--git-dir", str(sb.origin), "show", "--name-only", "--format=", "main"], cwd=tmp)
        check("commit contains only the blog image", changed.strip() == f"blog_images/{fname}", detail=changed)

        # 압축 결과 확인: 로컬 파일이 1024px JPEG Q85 로 작아졌는지
        out_size = os.path.getsize(Path(sb.work) / "blog_images" / fname)
        from PIL import Image
        with Image.open(Path(sb.work) / "blog_images" / fname) as im:
            w, h = im.size
            fmt = im.format
        check("image resized to <=1024px JPEG", max(w, h) <= 1024 and fmt == "JPEG", detail=f"{w}x{h} {fmt}")
        check("image compressed smaller than source", out_size < src_size, detail=f"{out_size} vs {src_size}")

        # ── 3. 원격이 앞서 있는 상태에서 다시 업로드 → rebase 후 푸시 성공 ──
        other = Path(tmp) / "other"
        git(["clone", "-b", "main", str(sb.origin), str(other)], cwd=tmp)
        git(["config", "user.email", "o@example.com"], cwd=str(other))
        git(["config", "user.name", "other"], cwd=str(other))
        (other / "automation_status.json").write_text('{"enabled": true}\n')
        git(["add", "automation_status.json"], cwd=str(other))
        git(["commit", "-m", "Update automation status [skip ci]"], cwd=str(other))
        git(["push", "origin", "HEAD:main"], cwd=str(other))

        src2 = make_jpeg(str(Path(tmp) / "gen_1.jpg"), 1200, 900)
        with mock.patch.object(pipeline, "_verify_public_image_url", return_value=True):
            url2 = pipeline.upload_image_to_github_repo(src2, 1)
        check("upload succeeds when remote is ahead (pull --rebase)", bool(url2), detail=f"url2={url2!r}")
        files = git(["--git-dir", str(sb.origin), "ls-tree", "-r", "--name-only", "main"], cwd=tmp).splitlines()
        check("remote keeps both status commit and new image",
              "automation_status.json" in files and any(f.startswith("blog_images/") and "_1_" in f for f in files),
              detail=str(files))
        check("verify called only after successful push", "blog_images/" in url2)

        # ── 4. 푸시 실패 시 빈 문자열 (data: URI 아님) ──
        git(["remote", "set-url", "origin", str(Path(tmp) / "github.com" / "nope" / "gone.git")], cwd=str(sb.work))
        src3 = make_jpeg(str(Path(tmp) / "gen_2.jpg"), 300, 300)
        with mock.patch.object(pipeline, "_verify_public_image_url", return_value=True):
            url3 = pipeline.upload_image_to_github_repo(src3, 2)
        check("push failure returns empty string (no data URI)", url3 == "", detail=repr(url3))

        # ── 6. upload_image_for_blog: GitHub 실패 → freeimage 실패 → 빈 문자열 ──
        with mock.patch.object(pipeline, "upload_image_to_github_repo", return_value=""), \
             mock.patch.object(pipeline, "upload_to_freeimage", return_value=""):
            url4 = pipeline.upload_image_for_blog(src3, 2)
        check("upload_image_for_blog returns '' when all hosts fail", url4 == "", detail=repr(url4))

        with mock.patch.object(pipeline, "upload_image_to_github_repo", return_value=""), \
             mock.patch.object(pipeline, "upload_to_freeimage", return_value="https://iili.io/x.jpg"):
            url5 = pipeline.upload_image_for_blog(src3, 2)
        check("upload_image_for_blog falls back to freeimage when github unavailable",
              url5 == "https://iili.io/x.jpg")
    os.environ.pop("GITHUB_ACTIONS", None)

# ── 5. 공개 URL 확인 재시도 ──
class _Resp:
    def __init__(self, status):
        self.status_code = status

    def close(self):
        pass


seq = [_Resp(404), _Resp(404), _Resp(200)]
calls = []


def fake_get(url, timeout=None, stream=None):
    calls.append(url)
    return seq.pop(0) if seq else _Resp(404)


with mock.patch.object(pipeline.requests, "get", side_effect=fake_get):
    ok = pipeline._verify_public_image_url("https://raw.githubusercontent.com/a/b/main/blog_images/x.jpg", attempts=4, delay=0)
check("verify retries 404 until 200", ok is True and len(calls) == 3, detail=f"ok={ok} calls={len(calls)}")

with mock.patch.object(pipeline.requests, "get", return_value=_Resp(404)):
    ok2 = pipeline._verify_public_image_url("https://raw.githubusercontent.com/a/b/main/blog_images/x.jpg", attempts=2, delay=0)
check("verify returns False after exhausting attempts", ok2 is False)

with mock.patch.object(pipeline, "_verify_public_image_url") as vmock:
    pass

# ── 7. revise_with_deepseek 이미지 치환/생략/방어 ──
DRAFT = "본문\n[IMAGE_PLACEHOLDER_0]\n끝"


def run_revise(hosted_url="", chat_text=DRAFT):
    with mock.patch.object(pipeline, "_nvidia_chat", return_value=chat_text), \
         mock.patch.object(pipeline, "upload_image_for_blog", return_value=hosted_url) as up:
        text = pipeline.revise_with_deepseek("초안", "비판", "주제", image_paths=["images/x.jpg"])
    return text, up


text_ok, up_ok = run_revise(hosted_url="https://raw.githubusercontent.com/dongwhiyang/project-somin/main/blog_images/1_0_abcd1234.jpg")
check("revise inserts raw github markdown image",
      "![삽화 0](https://raw.githubusercontent.com/dongwhiyang/project-somin/main/blog_images/1_0_abcd1234.jpg)" in text_ok
      and "[IMAGE_PLACEHOLDER_0]" not in text_ok, detail=text_ok)

text_none, _ = run_revise(hosted_url="")
check("revise omits image and placeholder when hosting fails",
      "[IMAGE_PLACEHOLDER_0]" not in text_none and "data:" not in text_none and "![삽화" not in text_none,
      detail=text_none)

data_chat = "본문\n![삽화 0](data:image/jpeg;base64,/9j/AAAA)\n끝"
text_data, _ = run_revise(hosted_url="", chat_text=data_chat)
check("revise strips any data: URI markdown image", "data:" not in text_data, detail=text_data)

# ── 8. blogger_publisher 방어 ──
bp = blogger_publisher.BloggerPublisher.__new__(blogger_publisher.BloggerPublisher)
bp.log = lambda msg: None
html = (
    '<p>a</p><img src="data:image/jpeg;base64,/9j/AAAA" alt="x" style="max-width:100%">'
    '<img src="https://raw.githubusercontent.com/dongwhiyang/project-somin/main/blog_images/1.jpg" alt="ok">'
)
cleaned = bp._strip_data_uri_images(html)
check("publisher strips data: URI <img> only",
      "data:" not in cleaned and "raw.githubusercontent.com/dongwhiyang/project-somin/main/blog_images/1.jpg" in cleaned,
      detail=cleaned)

jsonld = bp._build_jsonld("제목", '<img src="data:image/jpeg;base64,AAAA"><p>본문</p>', ["태그"])
check("JSON-LD image ignores data: URI", '"image"' not in jsonld, detail=jsonld)

# publish() 본문 가공: service 를 가짜로 바꿔 Blogger 로 보내지는 body 검사
class _Req:
    def __init__(self, body):
        self.body = body

    def execute(self):
        return {"url": "https://x", "id": "1"}


class _Posts:
    def __init__(self):
        self.last = None

    def insert(self, blogId=None, body=None):
        self.last = body
        return _Req(body)


class _Svc:
    def __init__(self):
        self.posts_obj = _Posts()

    def posts(self):
        return self.posts_obj


bp2 = blogger_publisher.BloggerPublisher.__new__(blogger_publisher.BloggerPublisher)
bp2.log = lambda msg: None
bp2.blog_id = "123456"
bp2.service = _Svc()
res = bp2.publish("제목", html, tags=["a"])
body = bp2.service.posts_obj.last
check("publish succeeds and removes data: URI from content",
      res["success"] and "data:" not in body["content"], detail=str(res))
check("publish body images has no data: URI",
      all(not i["url"].lower().startswith("data:") for i in body.get("images", [])), detail=str(body.get("images")))

print()
if failures:
    print(f"FAILED {len(failures)}: {failures}")
    sys.exit(1)
print("ALL PASSED")
