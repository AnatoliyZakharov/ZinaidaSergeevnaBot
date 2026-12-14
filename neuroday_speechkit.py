"""Opt-in short SpeechKit transcription for the isolated Web preview."""
import asyncio
import json
import re

from aiohttp import ClientError, ClientSession, ClientTimeout

from demo_core import Rejected

ENDPOINT = "https://stt.api.cloud.yandex.net/speech/v1/stt:recognize"
PCM_LIMIT = 16_000 * 2 * 9


class SpeechKit:
    def __init__(self, api_key):
        if not re.fullmatch(r"[A-Za-z0-9._~-]{16,512}", api_key):
            raise ValueError("Invalid Web SpeechKit credential")
        self.api_key = api_key

    async def __call__(self, recording):
        if not 2 <= len(recording) <= PCM_LIMIT or len(recording) % 2:
            raise Rejected(400, "Некорректная запись.")
        try:
            async with ClientSession(timeout=ClientTimeout(total=9), trust_env=False) as client:
                async with client.post(ENDPOINT, allow_redirects=False,
                                       headers={"Authorization": "Api-Key " + self.api_key,
                                                "Content-Type": "application/octet-stream"},
                                       params={"lang": "ru-RU", "format": "lpcm", "sampleRateHertz": "16000"},
                                       data=recording) as response:
                    if response.status == 200:
                        content = bytearray()
                        async for chunk in response.content.iter_chunked(4096):
                            content.extend(chunk)
                            if len(content) > 8192:
                                raise Rejected(502, "Не удалось распознать запись.")
                        result = json.loads(content)
                        if isinstance(result, dict) and isinstance(result.get("result"), str):
                            return result["result"]
        except (ClientError, TimeoutError, ValueError, RecursionError, asyncio.IncompleteReadError):
            pass
        raise Rejected(502, "Не удалось распознать запись.")
