import aiohttp
from typing import Optional, Tuple, List
from config.logger import setup_logging
from core.providers.asr.base import ASRProviderBase
from core.providers.asr.dto.dto import InterfaceType

TAG = __name__
logger = setup_logging()


class ASRProvider(ASRProviderBase):
    """2080 VoiceServer STT(8792) custom provider.

    POST <url>?language=<lang>  body = PCM16LE mono 16kHz
    -> {"text": "...", "language": "...", "probability": 0.9x}
    """

    def __init__(self, config, delete_audio_file):
        super().__init__()
        self.interface_type = InterfaceType.NON_STREAM
        self.url = (config.get("url") or "http://<GPU2080>:8792/stt").rstrip("/")
        self.language = config.get("language", "ko")
        self.timeout = float(config.get("timeout", 30))
        self.delete_audio_file = delete_audio_file
        self.output_dir = config.get("output_dir", "tmp/")

    def requires_file(self) -> bool:
        return False

    def prefers_temp_file(self) -> bool:
        return False

    async def speech_to_text(
        self,
        opus_data: List[bytes],
        session_id: str,
        artifacts=None,
    ) -> Tuple[Optional[str], Optional[str]]:
        pcm = None
        if artifacts is not None and getattr(artifacts, "pcm_bytes", None):
            pcm = artifacts.pcm_bytes
        if not pcm:
            pcm = b"".join(opus_data or [])
        if not pcm:
            return "", None

        url = f"{self.url}"
        if "?" in url:
            url += f"&language={self.language}"
        else:
            url += f"?language={self.language}"

        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    url,
                    data=pcm,
                    headers={"Content-Type": "application/octet-stream"},
                ) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        logger.bind(tag=TAG).error(f"[michel_stt] HTTP {resp.status}: {body[:200]}")
                        return "", None
                    data = await resp.json(content_type=None)
            text = (data.get("text") or "").strip()
            logger.bind(tag=TAG).info(
                f"[michel_stt] {len(pcm)/2/16000.0:.2f}s -> {len(text)} chars lang={data.get('language')}"
            )
            return text, None
        except Exception as e:
            logger.bind(tag=TAG).error(f"[michel_stt] error: {e}")
            return "", None
