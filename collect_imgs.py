import asyncio
import uuid
from pathlib import Path
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup
from PIL import Image

from semaphore import get_semaphore, set_semaphore


async def run_collect_imgs_and_context(
    links: list[str],
    context_size: int = 500,
    min_width: int = 300,
    min_height: int = 300,
) -> list[dict]:
    """
    Returns list of dicts with keys 'url', 'img_url', 'context_text_before', 'context_text_after', 'file_path'.
    Filters out images below the specified resolution.
    """
    set_semaphore("collect_imgs", 100)
    tasks = [_process_link(link, context_size, min_width, min_height) for link in links]
    results = []
    for i, coro in enumerate(asyncio.as_completed(tasks)):
        if i % 10 == 0:
            print(f"Processing link {i} / {len(tasks)}")
        results.extend(await coro)
    return results


async def _process_link(
    link: str, context_size: int, min_width: int, min_height: int
) -> list[dict]:
    async with get_semaphore("collect_imgs"):
        async with aiohttp.ClientSession() as session:
            try:
                async with session.get(link) as resp:
                    if resp.status != 200:
                        return []
                    html = await resp.text()
            except Exception:
                return []
    soup = BeautifulSoup(html, "html.parser")
    imgs = soup.find_all("img")
    # Insert a unique marker before each image for context extraction.
    markers = {}
    for idx, img in enumerate(imgs):
        marker = f"__IMG_MARKER_{idx}__"
        markers[idx] = marker
        img.insert_before(marker)
    full_text = soup.get_text(" ", strip=True)
    output = []
    for idx, img in enumerate(imgs):
        src = img.get("src")
        if not src:
            continue
        # Filter using width/height attributes if available.
        width_attr = img.get("width")
        height_attr = img.get("height")
        if width_attr and height_attr:
            try:
                width = int(width_attr)
                height = int(height_attr)
                if width < min_width or height < min_height:
                    continue
            except ValueError:
                pass
        before, after = _extract_text_around_full_text(
            full_text, markers[idx], context_size
        )
        file_path = await _download_image(src, link, min_width, min_height)
        if not file_path:
            continue
        output.append(
            {
                "url": link,
                "img_url": src,
                "context_text_before": before,
                "context_text_after": after,
                "file_path": file_path,
            }
        )
    return output


def _extract_text_around_full_text(
    full_text: str, marker: str, context_size: int
) -> tuple[str, str]:
    idx = full_text.find(marker)
    if idx == -1:
        return "", ""
    before = full_text[max(0, idx - context_size) : idx]
    after = full_text[idx + len(marker) : idx + len(marker) + context_size]
    return before, after


async def _download_image(
    img_url: str, base_url: str, min_width: int, min_height: int
) -> str:
    if img_url.startswith("//"):
        img_url = "https:" + img_url
    elif img_url.startswith("/"):
        img_url = urljoin(base_url, img_url)
    path = Path("imgs")
    path.mkdir(exist_ok=True)
    filename = path / f"{uuid.uuid4()}.jpg"
    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(img_url) as resp:
                if resp.status == 200:
                    content = await resp.read()
                    filename.write_bytes(content)
                else:
                    return ""
        except Exception:
            return ""
    try:
        with Image.open(filename) as img:
            width, height = img.size
            if width < min_width or height < min_height:
                filename.unlink(missing_ok=True)
                return ""
    except Exception:
        filename.unlink(missing_ok=True)
        return ""
    return str(filename)
