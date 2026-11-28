#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "requests>=2.31,<3",
# ]
# ///
"""Download paper PDFs by DOI: stage 1 Unpaywall OA, stage 2 Ego Lite with the CARSI session."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
UNPAYWALL = "https://api.unpaywall.org/v2/{doi}"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
DOI_RE = re.compile(r"10\.\d{4,9}/\S+")
MIN_PDF_BYTES = 10_000
EGO_APP = "ego lite"


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def normalize_doi(raw: str) -> str | None:
    match = DOI_RE.search(raw.strip())
    return match.group(0).rstrip(".,;)").lower() if match else None


def slug(text: str, limit: int = 60) -> str:
    text = re.sub(r"[^\w.-]+", "-", text, flags=re.UNICODE).strip("-._")
    return text[:limit] or "unknown"


def doi_suffix(doi: str) -> str:
    return slug(doi.split("/", 1)[-1])


def file_name(doi: str, author: str | None, year: str | int | None) -> str:
    """Build `Family_Year_DOIsuffix.pdf`; author may be "Family, Given" or "Given Family"."""
    author = (author or "").strip()
    family = author.split(",")[0] if "," in author else (author.split() or ["unknown"])[-1]
    year_text = str(year)[:4] if year else "nd"
    return f"{slug(family, 30)}_{year_text}_{doi_suffix(doi)}.pdf"


def is_pdf(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < MIN_PDF_BYTES:
        return False
    with path.open("rb") as handle:
        return handle.read(1024).lstrip().startswith(b"%PDF")


def unpaywall_lookup(session: requests.Session, doi: str, email: str) -> dict[str, Any] | None:
    try:
        resp = session.get(UNPAYWALL.format(doi=quote(doi, safe="/")), params={"email": email}, timeout=30)
    except requests.RequestException as error:
        log(f"[stage1] {doi}: Unpaywall request failed: {error}")
        return None
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        log(f"[stage1] {doi}: Unpaywall HTTP {resp.status_code}")
        return None
    return resp.json()


def download_direct(session: requests.Session, url: str, target: Path) -> bool:
    try:
        with session.get(url, timeout=90, stream=True, allow_redirects=True) as resp:
            if resp.status_code != 200:
                return False
            with target.open("wb") as handle:
                for chunk in resp.iter_content(1 << 16):
                    handle.write(chunk)
    except requests.RequestException:
        return False
    if is_pdf(target):
        return True
    target.unlink(missing_ok=True)
    return False


def stage1(dois: list[str], email: str, tmp: Path, delay: float) -> dict[str, dict[str, Any]]:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    results: dict[str, dict[str, Any]] = {}
    for index, doi in enumerate(dois):
        if index:
            time.sleep(delay)
        data = unpaywall_lookup(session, doi, email)
        meta = {"author": None, "year": None, "is_oa": False}
        if data:
            authors = data.get("z_authors") or []
            first = authors[0] if authors else {}
            meta = {
                "author": first.get("family") or first.get("raw_author_name"),
                "year": data.get("year"),
                "is_oa": bool(data.get("is_oa")),
            }
            locations = [data.get("best_oa_location")] + (data.get("oa_locations") or [])
            urls = [loc.get("url_for_pdf") for loc in locations if loc and loc.get("url_for_pdf")]
            for url in dict.fromkeys(urls):
                target = tmp / f"s1_{index}.pdf"
                if download_direct(session, url, target):
                    results[doi] = {**meta, "status": "downloaded", "stage": 1, "source": url, "tmp": target}
                    log(f"[stage1] {doi}: OA PDF downloaded")
                    break
        if doi not in results:
            reason = "oa_pdf_unreachable" if meta["is_oa"] else "not_oa"
            if not data:
                reason = "not_in_unpaywall"
            results[doi] = {**meta, "status": "pending", "stage1_reason": reason}
            log(f"[stage1] {doi}: {reason}, falling back to stage 2")
    return results


def notify_human(event: dict[str, Any]) -> None:
    what = {
        "captcha": "完成人机验证",
        "carsi_login": "通过机构登录（CARSI）完成认证并打开全文",
    }.get(event["reason"], "结束手动操作")
    log(
        f"[stage2] HUMAN_NEEDED {event['doi']}: 请在 Ego Lite 窗口中{what}，"
        f"完成后把控制权交还给 agent。页面：{event.get('url')}"
    )
    if sys.platform == "darwin":
        subprocess.run(["open", "-a", EGO_APP], check=False, capture_output=True)
        script = f'display notification "{what}后交还控制权" with title "论文下载需要人工操作" sound name "Glass"'
        subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


def stage2(pending: list[str], tmp: Path, human_timeout: int, delay: float) -> dict[str, dict[str, Any]]:
    if not shutil.which("ego-browser"):
        return {doi: {"status": "error", "stage": 2, "error": "ego-browser CLI not found"} for doi in pending}
    events_path = tmp / "events.jsonl"
    events_path.touch()
    config = {
        "items": [{"doi": doi, "tmpName": f"s2_{i}.pdf"} for i, doi in enumerate(pending)],
        "tmpDir": str(tmp),
        "humanTimeoutMs": human_timeout * 1000,
        "delayMs": int(delay * 1000),
        "spaceName": "paper-pdf-download",
    }
    template = (SCRIPT_DIR / "carsi_fetch.mjs").read_text(encoding="utf-8")
    script = template.replace("__CONFIG__", json.dumps(config, ensure_ascii=False), 1)
    proc = subprocess.Popen(
        ["ego-browser", "nodejs"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=tmp,
    )
    assert proc.stdin
    proc.stdin.write(script)
    proc.stdin.close()

    results: dict[str, dict[str, Any]] = {}
    offset = 0

    def drain() -> None:
        nonlocal offset
        with events_path.open(encoding="utf-8") as handle:
            handle.seek(offset)
            for line in handle:
                if not line.endswith("\n"):
                    break
                offset += len(line.encode("utf-8"))
                event = json.loads(line)
                kind = event.get("event")
                if kind == "human_needed":
                    notify_human(event)
                elif kind == "result":
                    results[event["doi"]] = {**event, "stage": 2}
                    log(f"[stage2] {event['doi']}: {event['status']}")
                else:
                    log(f"[stage2] {json.dumps(event, ensure_ascii=False)}")

    while proc.poll() is None:
        drain()
        time.sleep(1)
    drain()
    output = proc.stdout.read().strip() if proc.stdout else ""
    if output:
        log(f"[ego] {output}")
    for doi in pending:
        results.setdefault(doi, {"status": "error", "stage": 2, "error": f"ego-browser exited with {proc.returncode}"})
    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dois", nargs="*", help="DOI or DOI URL")
    parser.add_argument("--doi-file", type=Path, help="text file, one DOI per line")
    parser.add_argument("--out", type=Path, default=Path("papers"), help="output directory (default: ./papers)")
    parser.add_argument("--email", default=os.environ.get("UNPAYWALL_EMAIL"), help="Unpaywall email (env UNPAYWALL_EMAIL)")
    parser.add_argument("--stage", choices=["all", "1", "2"], default="all")
    parser.add_argument("--human-timeout", type=int, default=300, help="seconds to wait for manual steps")
    parser.add_argument("--delay", type=float, default=5.0, help="seconds between papers in stage 2")
    parser.add_argument("--overwrite", action="store_true", help="re-download existing files")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    raw = list(args.dois)
    if args.doi_file:
        raw += args.doi_file.read_text(encoding="utf-8").splitlines()
    dois, invalid = [], []
    for item in raw:
        if not item.strip() or item.lstrip().startswith("#"):
            continue
        doi = normalize_doi(item)
        (dois if doi else invalid).append(doi or item)
    dois = list(dict.fromkeys(dois))
    if not dois:
        print(json.dumps({"ok": False, "error": "no valid DOI", "invalid": invalid}, ensure_ascii=False))
        return 2
    if args.stage in {"all", "1"} and not args.email:
        print(json.dumps({"ok": False, "error": "Unpaywall needs an email: set UNPAYWALL_EMAIL or pass --email"}))
        return 2

    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    report: dict[str, dict[str, Any]] = {}
    todo = []
    for doi in dois:
        hit = next(out.glob(f"*_{doi_suffix(doi)}.pdf"), None)
        if hit and not args.overwrite:
            report[doi] = {"status": "exists", "path": str(hit)}
        else:
            todo.append(doi)

    with tempfile.TemporaryDirectory(prefix="ppd-") as tmp_name:
        tmp = Path(tmp_name)
        meta: dict[str, dict[str, Any]] = {}
        if args.stage in {"all", "1"} and todo:
            meta = stage1(todo, args.email, tmp, delay=1.0)
        if args.stage == "1":
            pending = []
        else:
            pending = [d for d in todo if meta.get(d, {}).get("status") != "downloaded"]
        s2 = stage2(pending, tmp, args.human_timeout, args.delay) if pending else {}

        for doi in todo:
            m = meta.get(doi, {})
            r = s2.get(doi) or m
            tmp_path = r.get("tmp") or (Path(r["path"]) if r.get("path") else None)
            entry: dict[str, Any] = {"status": r.get("status", "pending"), "stage": r.get("stage")}
            if r.get("status") == "downloaded" and tmp_path and is_pdf(tmp_path):
                author = m.get("author") or r.get("author")
                year = m.get("year") or (r.get("date") or "")[:4] or None
                final = out / file_name(doi, author, year)
                shutil.move(str(tmp_path), final)
                entry.update(status="downloaded", path=str(final), via=r.get("source") or r.get("method"))
            elif r.get("status") == "downloaded":
                entry.update(status="invalid_pdf", error="downloaded file is not a PDF")
            else:
                for key in ("stage1_reason", "error", "url"):
                    if r.get(key) or m.get(key):
                        entry[key] = r.get(key) or m.get(key)
            report[doi] = entry

    ok = sum(1 for e in report.values() if e["status"] in {"downloaded", "exists"})
    print(json.dumps({"ok": ok == len(dois), "downloaded": ok, "total": len(dois), "invalid": invalid,
                      "out": str(out), "results": report}, ensure_ascii=False, indent=2))
    return 0 if ok == len(dois) else 1


if __name__ == "__main__":
    sys.exit(main())
