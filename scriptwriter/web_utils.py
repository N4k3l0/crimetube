"""
web_utils.py — Shared web fetching and LLM utilities.

Used by create_project.py, discover.py, and other scriptwriter tools.
"""

import os
import sys
import pathlib

SCRIPTWRITER_DIR = pathlib.Path(__file__).parent.resolve()
PROJECT_ROOT = SCRIPTWRITER_DIR.parent


# ─── LLM calls ───────────────────────────────────────────────────────────────

async def _call_claude_async(system_prompt, user_msg, tools=None):
    from claude_agent_sdk import query, ClaudeAgentOptions, ResultMessage, AssistantMessage
    old_val = os.environ.pop("CLAUDECODE", None)
    try:
        result = ""
        longest_text = ""
        async for message in query(
            prompt=user_msg,
            options=ClaudeAgentOptions(
                allowed_tools=tools or [],
                disallowed_tools=["Write", "Edit", "NotebookEdit", "Bash"],
                system_prompt=system_prompt,
            ),
        ):
            if isinstance(message, ResultMessage):
                result = message.result
            elif isinstance(message, AssistantMessage):
                # Capture the longest text block as fallback
                for block in getattr(message, "content", []):
                    if hasattr(block, "text") and block.text:
                        if len(block.text) > len(longest_text):
                            longest_text = block.text
        # Use ResultMessage if available, fall back to longest assistant text
        return result if result else longest_text
    finally:
        if old_val is not None:
            os.environ["CLAUDECODE"] = old_val


def _call_claude(system_prompt, user_msg, tools=None):
    import anyio
    return anyio.run(_call_claude_async, system_prompt, user_msg, tools)


# ─── Web fetching (Python-based) ─────────────────────────────────────────────

def _fetch_url(url, timeout=15):
    """Fetch a URL and return its text content. Returns empty string on failure."""
    import requests as req
    from bs4 import BeautifulSoup
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
        r = req.get(url, headers=headers, timeout=timeout)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        # Remove script/style/nav elements
        for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
            tag.decompose()
        text = soup.get_text(separator="\n", strip=True)
        # Limit per page to avoid token bloat but keep enough for long-form articles
        return text[:15000]
    except Exception:
        return ""


def _fetch_wikipedia(topic):
    """Fetch Wikipedia article text and citation URLs for a topic."""
    import requests as req
    from bs4 import BeautifulSoup

    # Search Wikipedia for the article
    search_url = "https://en.wikipedia.org/w/api.php"
    params = {
        "action": "query", "list": "search", "srsearch": topic,
        "format": "json", "srlimit": 3,
    }
    try:
        r = req.get(search_url, params=params, timeout=10)
        results = r.json().get("query", {}).get("search", [])
    except Exception:
        return "", [], "No Wikipedia article found"

    if not results:
        return "", [], "No Wikipedia article found"

    title = results[0]["title"]
    print(f"    Found Wikipedia article: {title}", flush=True)

    # Fetch full article HTML to extract citation URLs
    html_url = f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
    citation_urls = []
    try:
        r = req.get(html_url, timeout=15)
        soup = BeautifulSoup(r.text, "html.parser")
        # Extract citation URLs from reference list
        for ref in soup.select("ol.references li a.external"):
            href = ref.get("href", "")
            if href.startswith("http") and "wikipedia" not in href:
                citation_urls.append(href)
    except Exception:
        pass

    # Fetch article text via API (cleaner than HTML parsing)
    text_params = {
        "action": "query", "titles": title, "prop": "extracts",
        "explaintext": True, "format": "json",
    }
    try:
        r = req.get(search_url, params=text_params, timeout=10)
        pages = r.json().get("query", {}).get("pages", {})
        article_text = list(pages.values())[0].get("extract", "")
    except Exception:
        article_text = ""

    return article_text, citation_urls, title


def _serper_key():
    val = os.environ.get("SERPER_API_KEY")
    if val:
        return val
    try:
        import secrets_local
        return getattr(secrets_local, "SERPER_API_KEY", "")
    except Exception:
        return ""


SERPER_API_KEY = _serper_key()


def _web_search(query_str, num_results=10):
    """Search the web using Serper.dev (Google results). Falls back to DuckDuckGo."""
    # Try Serper.dev first
    if SERPER_API_KEY:
        try:
            import requests as req
            r = req.post(
                "https://google.serper.dev/search",
                json={"q": query_str, "num": num_results},
                headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            urls = []
            for item in data.get("organic", []):
                if item.get("link"):
                    urls.append(item["link"])
            return urls[:num_results]
        except Exception as e:
            print(f"    Serper search failed: {e}", file=sys.stderr, flush=True)

    # Fallback to DuckDuckGo
    try:
        from ddgs import DDGS
        results = list(DDGS().text(query_str, max_results=num_results))
        return [r["href"] for r in results if r.get("href")]
    except Exception as e:
        print(f"    Web search failed: {e}", file=sys.stderr, flush=True)
        return []


def _fetch_urls_parallel(urls, max_workers=8, max_urls=20):
    """Fetch multiple URLs in parallel, return dict of url→text."""
    from concurrent.futures import ThreadPoolExecutor
    urls = urls[:max_urls]  # Cap to avoid excessive fetching
    results = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_fetch_url, url): url for url in urls}
        for future in futures:
            url = futures[future]
            try:
                text = future.result(timeout=20)
                if text and len(text) > 200:
                    results[url] = text
            except Exception:
                pass
    return results
