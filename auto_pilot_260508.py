import os
import re
import json
import time
import random
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

# 내부 모듈
from scraper import fetch_news_data, load_anchor_data
from pipeline import (
    call_llama_for_topics,
    generate_draft,
    critique_with_qwen,
    critique_with_mistral_small,
    run_cross_critique,
    is_publishable_text,
    CRITIQUE_SKIPPED_NOTICE,
    generate_image_from_nvidia,
    revise_with_deepseek,
    generate_seo_metadata,
    fix_non_korean_mixed,
    find_non_korean_issues
)
from blogger_publisher import BloggerPublisher

# 환경변수 로드
load_dotenv(override=True)

STATUS_FILE = "automation_status.json"

def load_status():
    if os.path.exists(STATUS_FILE):
        try:
            with open(STATUS_FILE, "r") as f:
                return json.load(f)
        except:
            pass
    return {"enabled": False, "last_run": 0, "next_run": 0}

def save_status(status):
    # 1. 로컬 저장
    with open(STATUS_FILE, "w") as f:
        json.dump(status, f, indent=2)
    # 2. 깃허브 동기화
    token = os.getenv("GITHUB_TOKEN", "")
    if token:
        try:
            import requests, base64
            repo = "dongwhiyang/project-somin"
            url = f"https://api.github.com/repos/{repo}/contents/{STATUS_FILE}"
            headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
            get_resp = requests.get(url, headers=headers)
            sha = get_resp.json().get("sha", "") if get_resp.status_code == 200 else ""
            content = json.dumps(status, indent=2).encode("utf-8")
            b64_content = base64.b64encode(content).decode("utf-8")
            requests.put(url, headers=headers, json={"message": "Auto Pilot Sync", "content": b64_content, "sha": sha})
        except:
            pass

def md_to_html(md_text):
    import re

    # 1. 마크다운 표를 HTML 표로 강제 변환 (초강력 버전)
    def parse_md_table(match):
        table_text = match.group(0).strip()
        rows = table_text.split('\n')
        if len(rows) < 2: return match.group(0)
        
        html = '<div style="overflow-x:auto; margin: 20px 0;"><table style="border-collapse: collapse; width: 100%; border: 1px solid #ddd; font-family: sans-serif;">'
        
        for i, row in enumerate(rows):
            if i == 1 and ('---' in row or '===' in row): continue
            
            cells = [c.strip() for c in row.split('|')]
            if cells and not cells[0]: cells.pop(0)
            if cells and not cells[-1]: cells.pop()
            
            if not cells: continue
            
            tag = 'th' if i == 0 else 'td'
            if i == 0:
                style = 'border: 1px solid #ddd; padding: 12px 15px; background-color: #667eea; color: white; text-align: center; font-weight: bold;'
            else:
                bg = 'background-color: #f8f9fa;' if i % 2 == 0 else 'background-color: #ffffff;'
                style = f'border: 1px solid #ddd; padding: 12px 15px; {bg}'
            
            html += '<tr>'
            for cell in cells:
                html += f'<{tag} style="{style}">{cell}</{tag}>'
            html += '</tr>'
            
        html += '</table></div>'
        return html

    # 표 패턴: | 로 시작해서 | 로 끝나는 행이 연속되는 모든 구간 (MULTILINE 필수)
    table_pattern = r'((?:^\s*\|.*\|[ \t]*$(?:\n|$))+)'
    html_output = re.sub(table_pattern, parse_md_table, md_text, flags=re.MULTILINE)

    # 2. 기타 마크다운 기본 변환
    html_output = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', html_output)
    html_output = re.sub(r'^### (.*?)$', r'<h3 style="border-left: 5px solid #667eea; padding-left:10px; color:#1a1a3e;">\1</h3>', html_output, flags=re.MULTILINE)
    html_output = re.sub(r'^## (.*?)$', r'<h2 style="background:#f8f9fa; padding:10px; border-radius:5px;">\1</h2>', html_output, flags=re.MULTILINE)
    html_output = re.sub(r'^# (.*?)$', r'<h2 style="background:#f8f9fa; padding:10px; border-radius:5px;">\1</h2>', html_output, flags=re.MULTILINE)
    html_output = re.sub(r'!\[(.*?)\]\((.*?)\)', r'<img src="\2" alt="\1" style="max-width:100%; height:auto;"><br>', html_output)
    
    html_output = html_output.replace('\n', '<br />')
    
    return html_output

def run_pipeline():
    print(f"\n[Automation Engine] Task Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    
    # 1. 뉴스 및 데이터 로드
    combined_text, _ = load_anchor_data()
    news_text, _, _ = fetch_news_data()
    
    # 2. 주제 선정
    print("[1/6] Analyzing and selecting topics...")
    topics = call_llama_for_topics(combined_text, news_text)
    all_topics = topics.get("exam", []) + topics.get("field", [])
    if not all_topics:
        print("ERROR: No topics selected.")
        if topics.get("_error"):
            print(f"ERROR detail: {str(topics['_error'])[:500]}")
        return False
        
    selected_topic = random.choice(all_topics)
    topic_only = re.sub(r"^\(.*?\)\s*", "", selected_topic).strip()
    print(f"Selected Topic: {topic_only}")

    # 3. 초안 작성
    print("[2/6] Generating technical draft...")
    draft = generate_draft(topic_only, combined_text, "", "")
    
    # 4. 병렬 비판 — 한쪽/둘 다 실패해도 파이프라인을 죽이지 않고 진행
    print("[3/6] Cross-critiquing (Parallel)...")
    critique_result = run_cross_critique(draft, topic_only)
    combined_crit = critique_result["combined"]
    if not combined_crit:
        print("[3/6] 비판 결과 없음 — 비판 단계를 건너뛰고 초안으로 진행합니다.")

    # 5. 이미지 생성
    print("[4/6] Generating AI illustrations...")
    image_prompts = re.findall(r'\[IMAGE_PROMPT:\s*(.*?)\]', combined_crit, re.DOTALL)
    image_paths = []
    for idx, p in enumerate(image_prompts[:2]):
        path = generate_image_from_nvidia(p, idx)
        if path:
            image_paths.append(path)

    # 6. 최종 수정 및 발행
    print("[5/6] Finalizing blog post...")
    try:
        final_text = revise_with_deepseek(
            draft, combined_crit or CRITIQUE_SKIPPED_NOTICE, topic_only, image_paths=image_paths
        )
    except Exception as e:
        print(f"[Fallback] 최종 수정 실패 ({type(e).__name__}: {str(e)[:300]}) — 이미 만든 초안으로 발행을 계속합니다.")
        final_text = draft
    final_text = re.sub(r"\[IMAGE_PLACE_?HOLDER_\d+\]", "", final_text)
    final_text = re.sub(r"\[IMAGE_PROMPT:.*?\]", "", final_text, flags=re.DOTALL)
    final_text = re.sub(r"</?think>", "", final_text, flags=re.IGNORECASE)
    # 한국어 전용 규칙 위반(중국어/한자 혼입, 한국어에 붙은 영어 조각)을 발행 전에 교정
    final_text = fix_non_korean_mixed(final_text)
    seo_data = generate_seo_metadata(topic_only, final_text)
    
    print("[6/6] Publishing to Google Blogger...")
    # 발행 직전 안전 정리: 잔여 이미지 자리표시자·이미지 프롬프트 태그·think 태그 제거
    final_text = re.sub(r"\[IMAGE_PLACE_?HOLDER_\d+\]", "", final_text)
    final_text = re.sub(r"\[IMAGE_PROMPT:.*?\]", "", final_text, flags=re.DOTALL)
    final_text = re.sub(r"</?think>", "", final_text, flags=re.IGNORECASE)

    # 품질 점검 로그 (한자/CJK 혼입 여부)
    remaining_issues = find_non_korean_issues(final_text)
    if remaining_issues:
        print(f"[QA] 발행 전 비한국어 의심 표현 {len(remaining_issues)}건: {remaining_issues[:8]}")
    else:
        print("[QA] 발행 전 한자/CJK·영어 혼입 없음")
    print(f"[QA] final_text chars={len(final_text)}")

    # 품질 가드: 빈 본문·퇴화된 본문은 발행하지 않음
    if not is_publishable_text(final_text):
        print(f"[ERROR] 최종 본문이 비었거나 너무 짧습니다 (chars={len(final_text.strip())}) — 발행을 중단합니다.")
        return False

    html_content = md_to_html(final_text)
    seo_tags = seo_data.get("seo_tags", []) if seo_data else []
    
    pub = BloggerPublisher()
    result = pub.publish(title=topic_only, html_content=html_content, tags=seo_tags)
    
    if result["success"]:
        print(f"SUCCESS: Published! {result.get('url', '')}")
        return True
    else:
        print(f"FAILED: {result.get('message', 'Unknown error')}")
        return False

if __name__ == "__main__":
    status = load_status()
    
    if not status.get("enabled"):
        print("[Notice] Automation switch is OFF. Stopping task.")
        exit(0)
        
    is_manual = os.getenv("GITHUB_EVENT_NAME", "") == "workflow_dispatch"
    now = time.time()
    if not is_manual and now < status.get("next_run", 0):
        remaining = int((status["next_run"] - now) / 60)
        print(f"[Wait] Approx. {remaining} minutes left until next run.")
        exit(0)

    # 실행!
    try:
        success = run_pipeline()
    except Exception as e:
        print(f"[ERROR] Auto Pilot pipeline raised an exception: {type(e).__name__}: {e}")
        raise SystemExit(1)

    if not success:
        print("[ERROR] Auto Pilot pipeline failed — automation_status.json is not updated.")
        raise SystemExit(1)

    # 다음 실행 시간 설정 (4~5시간 사이 랜덤)
    interval = random.uniform(4 * 3600, 5 * 3600)
    status["last_run"] = time.time()
    status["next_run"] = time.time() + interval
    save_status(status)
    print(f"Next Run Scheduled: {datetime.fromtimestamp(status['next_run']).strftime('%Y-%m-%d %H:%M:%S')}")
