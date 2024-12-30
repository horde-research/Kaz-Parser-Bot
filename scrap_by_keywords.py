from openai import AsyncOpenAI

from semaphore import set_semaphore


async def parse_for_keywords(keywords: list[str]):
    set_semaphore("gpt-4", 100)
    client = AsyncOpenAI()
    print(client)
