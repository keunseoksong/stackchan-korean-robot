# Models

No weights in this repo.

| Role | Model | Source | Notes |
|---|---|---|---|
| ASR | `faster-whisper-large-v3-turbo` | https://huggingface.co/Systran/faster-whisper-large-v3-turbo | served by `local-voice-server` on `:8792` |
| VAD | Silero VAD | https://github.com/snakers4/silero-vad | `upstream-server/models/snakers4_silero-vad` |
| TTS | `Qwen3-TTS-12Hz-0.6B-CustomVoice` | https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice | `:8791`, speaker `sohee` |
| LLM | any OpenAI-compatible local model | e.g. koboldcpp / Strata | configured on the bridge (`:8778`), model id `michel-local` |
| Font | Noto Sans CJK KR | https://github.com/notofonts/noto-cjk | subsetted with `lv_font_conv` into `font_puhui_kr_20_4.bin` |

Font regeneration: see `firmware/tools/make_font.py` (+ `gen_metrics.py`, `verify_render.py`).
