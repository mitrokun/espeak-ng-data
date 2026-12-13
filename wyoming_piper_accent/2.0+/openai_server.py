import argparse
import asyncio
import io
import logging
import struct
import wave
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error as WyomingError
from wyoming.event import Event
from wyoming.info import Info
from wyoming.tts import Synthesize, SynthesizeVoice

from .handler import PiperEventHandler

_LOGGER = logging.getLogger(__name__)

OPENAI_DUMMY_MODELS = {
    "tts-1", "tts-1-hd", "gpt-4o-mini-tts", "gpt-4o-audio-preview", "piper", "default", ""
}
OPENAI_DUMMY_VOICES = {
    "alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer", "verse", "default", ""
}


class InMemoryPiperHandler(PiperEventHandler):
    """
    Обёртка над вашим PiperEventHandler, которая работает напрямую в памяти 
    без TCP-сокетов, складывая аудио-события в asyncio.Queue.
    """
    def __init__(
        self,
        wyoming_info: Info,
        cli_args: argparse.Namespace,
        voices_info: Dict[str, Any],
        accentor: Optional[Any],
    ) -> None:
        # Передаем пустые reader/writer, так как мы переопределяем write_event
        super().__init__(wyoming_info, cli_args, voices_info, accentor, None, None)
        self.queue: asyncio.Queue[Optional[Event]] = asyncio.Queue()

    async def write_event(self, event: Event) -> None:
        await self.queue.put(event)


def create_wav_header(sample_rate: int, bits_per_sample: int, channels: int) -> bytes:
    chunk_size = 0xFFFFFFFF
    final_data_size = 0xFFFFFFFF
    byte_rate = sample_rate * channels * bits_per_sample // 8
    block_align = channels * bits_per_sample // 8
    return struct.pack(
        "<4sL4s4sLHHLLHH4sL",
        b"RIFF", chunk_size, b"WAVE", b"fmt ", 16, 1,
        channels, sample_rate, byte_rate, block_align,
        bits_per_sample, b"data", final_data_size,
    )


def parse_voice_and_speaker(identifier: str) -> Tuple[Optional[str], Optional[str]]:
    identifier = identifier.strip()
    if not identifier:
        return None, None
    for sep in ("#", ":", "/"):
        if sep in identifier:
            v_name, spk = identifier.split(sep, 1)
            return v_name.strip() or None, spk.strip() or None
    return identifier, None


def resolve_target_voice(
    model_field: str, voice_field: str, default_voice: str
) -> Tuple[Optional[str], Optional[str]]:
    m_clean = (model_field or "").strip()
    v_clean = (voice_field or "").strip()

    is_m_dummy = m_clean.lower() in OPENAI_DUMMY_MODELS
    is_v_dummy = v_clean.lower() in OPENAI_DUMMY_VOICES

    if not is_v_dummy:
        return parse_voice_and_speaker(v_clean)
    if not is_m_dummy:
        return parse_voice_and_speaker(m_clean)
    return parse_voice_and_speaker(default_voice)


class OpenAISpeechRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    input: str
    model: str = "tts-1"
    voice: str = "alloy"
    response_format: Optional[str] = Field(default="wav")
    speed: Optional[float] = Field(default=1.0)
    stream: Optional[bool] = Field(default=False)


def create_openai_app(
    wyoming_info: Info,
    cli_args: argparse.Namespace,
    voices_info: Dict[str, Any],
    accentor: Optional[Any],
) -> FastAPI:
    app = FastAPI(title="Piper Built-in OpenAI API", version="1.0.0")

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/v1/models")
    async def list_models():
        models_data = []
        for tts_prog in wyoming_info.tts:
            for voice in tts_prog.voices:
                models_data.append({
                    "id": voice.name,
                    "object": "model",
                    "created": 1700000000,
                    "owned_by": "piper",
                    "description": voice.description or voice.name,
                })
                if voice.speakers:
                    for spk in voice.speakers:
                        models_data.append({
                            "id": f"{voice.name}#{spk.name}",
                            "object": "model",
                            "created": 1700000000,
                            "owned_by": "piper",
                        })
        for dummy in ("tts-1", "gpt-4o-mini-tts"):
            models_data.append({"id": dummy, "object": "model", "created": 1700000000, "owned_by": "openai"})
        return {"object": "list", "data": models_data}

    @app.get("/v1/voices")
    @app.get("/v1/audio/voices")
    async def list_voices():
        return {
            "voices": [
                {
                    "id": v.name,
                    "name": v.description or v.name,
                    "languages": v.languages,
                    "speakers": [s.name for s in v.speakers] if v.speakers else [],
                }
                for prog in wyoming_info.tts
                for v in prog.voices
            ]
        }

    @app.post("/v1/audio/speech", response_class=Response)
    async def speech(request: OpenAISpeechRequest):
        if not request.input or not request.input.strip():
            raise HTTPException(status_code=400, detail="Input text is empty")

        voice_name, speaker_name = resolve_target_voice(
            request.model, request.voice, cli_args.voice
        )
        req_fmt = (request.response_format or "wav").lower()
        is_raw_pcm = (req_fmt == "pcm")
        media_type = "audio/pcm" if is_raw_pcm else "audio/wav"

        handler = InMemoryPiperHandler(wyoming_info, cli_args, voices_info, accentor)
        voice_opts = SynthesizeVoice(name=voice_name, speaker=speaker_name)
        syn_event = Synthesize(text=request.input, voice=voice_opts).event()

        if request.speed and request.speed != 1.0:
            syn_event.data["length_scale"] = round(1.0 / max(0.1, min(request.speed, 5.0)), 3)

        async def _run_synthesis():
            try:
                await handler.handle_event(syn_event)
            except Exception as e:
                _LOGGER.error(f"OpenAI synthesis error: {e}")
            finally:
                await handler.queue.put(None)  # Сигнал окончания потока

        # Запускаем генерацию в фоне, а сами читаем очередь
        synth_task = asyncio.create_task(_run_synthesis())

        if request.stream:
            async def stream_generator() -> AsyncGenerator[bytes, None]:
                header_sent = is_raw_pcm
                try:
                    while (event := await handler.queue.get()) is not None:
                        if not header_sent and AudioStart.is_type(event.type):
                            a_start = AudioStart.from_event(event)
                            yield create_wav_header(a_start.rate, a_start.width * 8, a_start.channels)
                            header_sent = True
                        elif AudioChunk.is_type(event.type):
                            yield AudioChunk.from_event(event).audio
                        elif AudioStop.is_type(event.type):
                            break
                        elif WyomingError.is_type(event.type):
                            err = WyomingError.from_event(event)
                            _LOGGER.error(f"OpenAI Stream Error: {err.text}")
                            break
                finally:
                    if not synth_task.done():
                        synth_task.cancel()

            return StreamingResponse(stream_generator(), media_type=media_type)

        else:
            audio_params: Optional[AudioStart] = None
            chunks: List[bytes] = []
            while (event := await handler.queue.get()) is not None:
                if AudioStart.is_type(event.type):
                    audio_params = AudioStart.from_event(event)
                elif AudioChunk.is_type(event.type):
                    chunks.append(AudioChunk.from_event(event).audio)
                elif AudioStop.is_type(event.type):
                    break
                elif WyomingError.is_type(event.type):
                    err = WyomingError.from_event(event)
                    status = 404 if err.code == "voice_not_found" else 500
                    raise HTTPException(status_code=status, detail=err.text)

            await synth_task

            if not audio_params or not chunks:
                raise HTTPException(status_code=500, detail="No audio generated")

            pcm_data = b"".join(chunks)
            if is_raw_pcm:
                return Response(content=pcm_data, media_type=media_type)

            with io.BytesIO() as wav_io:
                with wave.open(wav_io, "wb") as wav_writer:
                    wav_writer.setframerate(audio_params.rate)
                    wav_writer.setsampwidth(audio_params.width)
                    wav_writer.setnchannels(audio_params.channels)
                    wav_writer.writeframes(pcm_data)
                return Response(content=wav_io.getvalue(), media_type=media_type)

    return app


async def start_openai_server(
    host: str,
    port: int,
    wyoming_info: Info,
    cli_args: argparse.Namespace,
    voices_info: Dict[str, Any],
    accentor: Optional[Any],
) -> None:
    import uvicorn

    app = create_openai_app(wyoming_info, cli_args, voices_info, accentor)
    config = uvicorn.Config(app, host=host, port=port, log_config=None, access_log=False)
    server = uvicorn.Server(config)
    _LOGGER.info(f"OpenAI TTS API enabled on http://{host}:{port}/v1/audio/speech")
    await server.serve()