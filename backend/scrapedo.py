"""Scrape.do client — fetches a URL and returns its content as markdown.

Needs SCRAPEDO_TOKEN in the environment. Returns "" on any failure so callers can
fall back to another scraper.
"""
import os
import httpx

SCRAPEDO_TOKEN = os.environ.get("SCRAPEDO_TOKEN", "")
_API = "https://api.scrape.do/"


def is_configured() -> bool:
    return bool(os.environ.get("SCRAPEDO_TOKEN", ""))


async def scrape_markdown(url: str, timeout: float = 60.0, render: bool = False) -> str:
    token = os.environ.get("SCRAPEDO_TOKEN", "")
    if not token:
        return ""
    params = {"token": token, "url": url, "output": "markdown"}
    if render:
        params["render"] = "true"
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as http:
            resp = await http.get(_API, params=params)
        if resp.status_code >= 400:
            print(f"[Scrape.do] {resp.status_code} for {url[:60]}: {resp.text[:120]}")
            return ""
        return resp.text.strip()
    except Exception as exc:
        print(f"[Scrape.do] error for {url[:60]}: {exc}")
        return ""
