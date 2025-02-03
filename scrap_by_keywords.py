import asyncio
import json
import os
import random
from pathlib import Path

import aiohttp
import fire
import tenacity
from dotenv import load_dotenv
from openai import AsyncOpenAI

from collect_imgs import run_collect_imgs_and_context
from semaphore import get_semaphore, set_semaphore
from utils_openai import call_gpt4

load_dotenv()
SERPER_API_KEY = os.environ["SERPER_API_KEY"]
SCRAPE_URL = "https://scrape.serper.dev"
SEARCH_URL = "https://google.serper.dev/search"


@tenacity.retry(
    wait=tenacity.wait_fixed(1),
    stop=tenacity.stop_after_attempt(3),
    retry=tenacity.retry_if_exception_type(Exception),
)
async def expand_queries(
    client: AsyncOpenAI, keyword: str, queries_to_generate_per_keyword: int
) -> list[str]:
    prompt = f"""
I need to explore various angles about the keyword: "{keyword}".
Generate exactly {queries_to_generate_per_keyword} Google search queries in Russian and then {queries_to_generate_per_keyword} Google search queries in Kazakh.
Your search queries have to cover different aspects of the keyword "{keyword}".
For example, for a personality you might want to cover biography, recent news, controversies, works, heritage, achievements, or any unique aspects you find relevant.
For more abstract search queries you might want to cover definitions, history, applications, examples, or any unique aspects you find relevant.
All queries should be related to Kazakh language, culture, history of Kazakhstan, or any other aspect of Kazakhstan.
Output each query on a separate line, nothing else.
"""
    response = await call_gpt4(client, prompt=prompt)
    lines = [line.strip() for line in response.splitlines() if line.strip()]
    print(f"Queries for '{keyword}': {lines}")
    assert (
        len(lines) == 2 * queries_to_generate_per_keyword
    ), f"Expected {2 * queries_to_generate_per_keyword} queries, got {len(lines)}"
    return lines + [keyword]


@tenacity.retry(
    wait=tenacity.wait_fixed(1),
    stop=tenacity.stop_after_attempt(3),
    retry=tenacity.retry_if_exception_type(Exception),
)
async def search_serper_api(query: str, max_results: int, lang: str) -> dict:
    async with get_semaphore("serper"):
        data = {"q": query, "hl": lang, "num": max_results}
        headers = {"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"}
        async with aiohttp.ClientSession() as session:
            async with session.post(SEARCH_URL, json=data, headers=headers) as resp:
                return await resp.json()


def deduplicate(items: list[dict] | dict) -> list[dict]:
    seen = set()
    out = []
    if isinstance(items, dict) and "organic" in items:
        items = [items]
    for block in items:
        if not block or "organic" not in block:
            continue
        for entry in block["organic"]:
            link = entry.get("link")
            if link and link not in seen:
                seen.add(link)
                out.append(entry)
    return out


@tenacity.retry(
    wait=tenacity.wait_fixed(1),
    stop=tenacity.stop_after_attempt(3),
    retry=tenacity.retry_if_exception_type(Exception),
)
async def choose_top_search_results(
    client: AsyncOpenAI,
    search_results: list[dict],
    top_results_to_get: int,
    keyword: str,
) -> list[dict]:
    listing = "\n".join(
        f"{idx + 1}. {r['title']} ({r['link']}): {r['snippet']}"
        for idx, r in enumerate(search_results)
    )
    prompt = f"""
You have a list of search results related to '{keyword}'. Please select {top_results_to_get * 2} distinct results that cover diverse aspects of the topic.
Exactly {top_results_to_get} results should be selected from the Russian search results and exactly {top_results_to_get} results should be selected from the Kazakh search results.
Here is the list:
{listing}
Return only the item numbers (one per line), with no extra commentary.
Start with the most relevant, complete, and informative results.
Results should be related to Kazakh language, culture, history of Kazakhstan, or any other aspect of Kazakhstan.
Example of valid output:
3
1
5
...
"""
    response = await call_gpt4(client, prompt=prompt)

    chosen = []
    for token in response.split("\n"):
        idx = int(token.strip(".,-")) - 1
        if 0 <= idx < len(search_results):
            chosen.append(search_results[idx])
        else:
            raise Exception(f"Invalid index: {idx}")
    verbose_chosen = ", ".join([f'"{r["title"]}" ({r["link"]})' for r in chosen])
    print(f"Chosen results for '{keyword}': {verbose_chosen}")
    return chosen[: top_results_to_get * 2]


async def parse_page(link: str, idx: int) -> tuple[dict, int]:
    async with get_semaphore("serper"):
        data = {"url": link}
        headers = {"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"}
        async with aiohttp.ClientSession() as session:
            async with session.post(SCRAPE_URL, json=data, headers=headers) as resp:
                try:
                    return await resp.json(), idx
                except Exception as e:
                    print(f"Error parsing page {link}: {e}")
                    return {"text": ""}, idx


async def process_keyword(
    client: AsyncOpenAI,
    keyword: str,
    google_results_to_get_per_query: int,
    top_results_to_get: int,
    queries_to_generate_per_keyword: int,
) -> tuple[list[dict], str]:
    expansions = await expand_queries(client, keyword, queries_to_generate_per_keyword)
    ru_queries = expansions[:queries_to_generate_per_keyword]
    kk_queries = expansions[queries_to_generate_per_keyword:]

    search_calls = [
        search_serper_api(q, google_results_to_get_per_query, "ru") for q in ru_queries
    ] + [
        search_serper_api(q, google_results_to_get_per_query, "kk") for q in kk_queries
    ]

    results = []
    for i, coro in enumerate(asyncio.as_completed(search_calls)):
        if i % 10 == 0:
            print(f"Processing query {i} / {len(search_calls)}")
        chunk = await coro
        results.append(chunk)

    deduped = deduplicate(results)
    random.shuffle(deduped)  # Prevent bias based on query order
    top_results = await choose_top_search_results(
        client, deduped, top_results_to_get, keyword
    )

    parse_calls = [parse_page(r["link"], i) for i, r in enumerate(top_results)]
    pages = []
    for i, coro in enumerate(asyncio.as_completed(parse_calls)):
        if i % 10 == 0:
            print(f"Processing page {i} / {len(parse_calls)}")
        parsed, idx = await coro
        if not parsed.get("text", ""):
            print(f"Empty text for page {top_results[idx]['link']}")
            continue
        pages.append(
            {
                "url": top_results[idx]["link"],
                "google_snippet": top_results[idx].get("snippet", ""),
                "full_text": parsed.get("text", ""),
            }
        )
    return pages, keyword


async def main(
    keywords_json: str,
    output_json: str,
    google_results_to_get_per_query: int = 10,
    top_results_to_get: int = 5,
    queries_to_generate_per_keyword: int = 3,
    collect_imgs_and_context: bool = False,
) -> None:
    set_semaphore("gpt-4", 100)
    set_semaphore("serper", 100)
    client = AsyncOpenAI()

    with open(keywords_json, "r", encoding="utf-8") as f:
        keywords = json.load(f)

    result = {}
    tasks = [
        process_keyword(
            client,
            kw,
            google_results_to_get_per_query,
            top_results_to_get,
            queries_to_generate_per_keyword,
        )
        for kw in keywords
    ]
    for i, coro in enumerate(asyncio.as_completed(tasks)):
        if i % 10 == 0:
            print(f"Processing keyword {i} / {len(tasks)}")
        pages, keyword = await coro
        result[keyword] = pages

    Path(output_json).parent.mkdir(parents=True, exist_ok=True)
    with open(output_json, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    if collect_imgs_and_context:
        flat_urls = [
            page["url"]
            for pages in result.values()
            for page in pages
            if page.get("url")
        ]
        imgs_with_context = await run_collect_imgs_and_context(flat_urls)
        json.dump(
            imgs_with_context,
            open(output_json.replace(".json", "_imgs.json"), "w", encoding="utf-8"),
            ensure_ascii=False,
            indent=2,
        )


def run(
    keywords_json: str,
    output_json: str,
    google_results_to_get_per_query: int = 10,
    top_results_to_get: int = 5,
    queries_to_generate_per_keyword: int = 3,
    collect_imgs_and_context: bool = False,
) -> None:
    asyncio.run(
        main(
            keywords_json,
            output_json,
            google_results_to_get_per_query,
            top_results_to_get,
            queries_to_generate_per_keyword,
            collect_imgs_and_context,
        )
    )


if __name__ == "__main__":
    fire.Fire(run)
