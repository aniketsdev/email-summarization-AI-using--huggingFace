# pip install beautifulsoup4 requests
import os
import re
import imaplib
import email
import requests
from bs4 import BeautifulSoup
from typing import Optional, List
from dotenv import load_dotenv

load_dotenv()

IMAP_HOST = os.environ["IMAP_HOST_ENV"]
USERNAME = os.environ["USERNAME_ENV"]
PASSWORD = os.environ["PASSWORD_ENV"]

API_URL = os.environ["API_URL_ENV"]
headers = {
    "Authorization": f"Bearer {os.environ["API_KEY_ENV"]}",
}

##########################
# Helpers
##########################
def html_to_text(html: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    # remove scripts/styles
    for s in soup(["script", "style"]):
        s.decompose()
    text = soup.get_text("\n")
    # collapse repeated whitespace
    text = re.sub(r'\n\s*\n+', '\n\n', text).strip()
    return text

def strip_quoted_text(text: str) -> str:
    # common heuristic patterns to remove quoted replies & signatures
    # remove blocks starting with common reply headers like "On <date>, X wrote:"
    text = re.split(r'\nOn .* wrote:\n', text)[0]
    text = re.split(r'\nFrom: .*', text)[0]
    # remove leading '>' quote lines
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith('>')]
    text = "\n".join(lines)
    # remove typical signature divider
    text = text.split("\n-- \n")[0]
    return text.strip()

def safe_extract_html(msg: email.message.EmailMessage) -> Optional[str]:
    # prefer text/html, else text/plain
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == 'text/html':
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or 'utf-8', errors='replace')
        for part in msg.walk():
            if part.get_content_type() == 'text/plain':
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or 'utf-8', errors='replace')
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            return payload.decode(msg.get_content_charset() or 'utf-8', errors='replace')
    return None

def chunk_text(text: str, max_chars: int = 3000) -> List[str]:
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        # try to break at last newline or sentence end to keep chunks coherent
        if end < len(text):
            nl = text.rfind("\n", start, end)
            if nl > start + 100:  # ensure some minimum chunk size
                end = nl
            else:
                # fallback: break at last space
                sp = text.rfind(" ", start, end)
                if sp > start + 100:
                    end = sp
        chunks.append(text[start:end].strip())
        start = end
    return chunks

##########################
# LLM call
##########################
def call_llm_summarize(text: str) -> str:
    chunks = chunk_text(text)
    combined_bullets = []
    for i, c in enumerate(chunks):
        prompt = (
            "Summarize the following email in up to 5 concise bullets. "
            "Also list action items separately under 'Action items:'.\n\n"
            f"EMAIL PART {i+1}:\n{c}\n\nBullets:"
        )
        payload = {
            "messages": [{"role": "user", "content": prompt}],
            "model": "openai/gpt-oss-20b:groq"
        }
        resp = requests.post(API_URL, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        # defensive access
        choice = data.get("choices", [{}])[0]
        # some providers name it slightly differently; try both
        content = None
        if "message" in choice and isinstance(choice["message"], dict):
            content = choice["message"].get("content")
        if content is None:
            content = choice.get("text") or choice.get("message") or ""
        combined_bullets.append(content.strip())
    # combine chunk summaries into one succinct summary
    if len(combined_bullets) == 1:
        return combined_bullets[0]
    # ask LLM to merge chunk summaries into a single final summary
    merge_prompt = (
        "Merge the following partial summaries of the same email into a single cohesive summary. "
        "Keep up to 6 bullets total and list action items once.\n\n"
        + "\n\n---\n\n".join(combined_bullets)
    )
    payload = {
        "messages": [{"role": "user", "content": merge_prompt}],
        "model": "openai/gpt-oss-20b:groq"
    }
    resp = requests.post(API_URL, headers=headers, json=payload)
    resp.raise_for_status()
    data = resp.json()
    merged = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    return merged.strip()

##########################
# IMAP flow: fetch unread & summarize
##########################
def process_unread_inbox():
    if not PASSWORD:
        raise RuntimeError("Set GMAIL_APP_PASSWORD env var (app password or oauth token)")
    M = imaplib.IMAP4_SSL(IMAP_HOST)
    try:
        M.login(USERNAME, PASSWORD)
        M.select('INBOX')
        typ, msgnums = M.search(None, 'UNSEEN')
        if typ != 'OK':
            print("No messages or search failed.")
            return
        for num in msgnums[0].split():
            typ, data = M.fetch(num, '(RFC822)')
            if typ != 'OK' or not data or not data[0]:
                continue
            raw_bytes = data[0][1]
            msg = email.message_from_bytes(raw_bytes)
            html = safe_extract_html(msg) or ""
            text = html_to_text(html)
            if not text:
                # fallback: raw payload text
                text = msg.get_payload(decode=True) or ""
                if isinstance(text, bytes):
                    text = text.decode(msg.get_content_charset() or 'utf-8', errors='replace')
            text = strip_quoted_text(text)
            try:
                summary = call_llm_summarize(text)
            except Exception as e:
                print("LLM call failed:", e)
                summary = "[LLM failed: see logs]"
            print("From:", msg.get('From'))
            print("Subject:", msg.get('Subject'))
            print("Summary:\n", summary)
            # mark seen
            M.store(num, '+FLAGS', '\\Seen')
    finally:
        try:
            M.logout()
        except Exception:
            pass

if __name__ == "__main__":
    process_unread_inbox()
