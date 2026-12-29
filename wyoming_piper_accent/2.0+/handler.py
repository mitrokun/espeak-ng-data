"""Event handler for clients of the server."""

import argparse
import asyncio
import datetime
import json
import logging
import random
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import regex as re

try:
    from piper_tts import PiperVoice, SynthesisConfig
except ImportError:
    from piper import PiperVoice, SynthesisConfig

from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import Describe, Info
from wyoming.server import AsyncEventHandler
from wyoming.tts import (
    Synthesize,
    SynthesizeChunk,
    SynthesizeStart,
    SynthesizeStop,
    SynthesizeStopped,
)

from .download import VoiceNotFoundError, ensure_voice_exists, find_voice
from .homographs import get_correction_words
from .sentence_boundary import SentenceBoundaryDetector
from .espeak_fixes import _ESPEAK_REGEX

_LOGGER = logging.getLogger(__name__)

try:
    from .english_normalizer import EnglishNormalizer
    ENG_AVAILABLE = True
except ImportError:
    EnglishNormalizer = None
    ENG_AVAILABLE = False

try:
    from .russian_normalizer import RussianNormalizer
    RUS_AVAILABLE = True
except ImportError:
    RussianNormalizer = None
    RUS_AVAILABLE = False

try:
    from .openvino_backend import (
        OV_AVAILABLE,
        apply_ort_no_spin,
        attach_hybrid_decoder,
    )
except ImportError:
    OV_AVAILABLE = False
    apply_ort_no_spin = None
    attach_hybrid_decoder = None


def _ts() -> str:
    """Возвращает абсолютный таймстемп с миллисекундами."""
    return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]


# --- ПРЕДКОМПИЛИРОВАННЫЕ КОНСТАНТЫ И РЕГУЛЯРНЫЕ ВЫРАЖЕНИЯ ---

_STRESS_MARK = "\u0301"
_RUSSIAN_VOWELS = "аеёиоуыэюяАЕЁИОУЫЭЮЯ"
_RUSSIAN_VOWELS_SET = frozenset(_RUSSIAN_VOWELS)
_PUNCTUATION = ".,!?:[]{}<>'—–-/"

# Поиск слов целиком (включая '+' и '\u0301'), чтобы слова с ручным ударением
# не резались на части и не триггерили модель
_WORDS_PATTERN = re.compile(r'[\p{L}\u0301+]+')

# Разделитель текста по пробелам и знакам пунктуации (для раскрытия ручных ударений)
_SPLIT_PATTERN = re.compile(f"([\\s{re.escape(_PUNCTUATION)}]+)")

# Поиск ручного маркера ударения (+а, +е и т.д.)
_USER_STRESS_PATTERN = re.compile(rf"\+([{_RUSSIAN_VOWELS}])")

# Для RUAccent v2: 'о\u0301' -> '+о' (длина строки сохраняется: 2 -> 2 символа)
_ACUTE_VOWEL_PATTERN = re.compile(rf"([{_RUSSIAN_VOWELS}])\u0301")

# Проверка наличия английских и кириллических букв в тексте
_LATIN_CHECK_PATTERN = re.compile(r'[a-zA-Z]')
_CYRILLIC_CHECK_PATTERN = re.compile(r'[а-яА-ЯёЁ]')


def preprocess_text_for_stress(
    text: str, accentor: Optional[Any], user_marker: str = "+"
) -> str:
    current_text = text
    bypassed = False
    failed = False

    correction_words = get_correction_words() if accentor else None

    # --- 1. RUACCENT V2 И МАСКИРОВКА ESPEAK ---
    if accentor and correction_words:
        # Спаны фраз eSpeak в исходном тексте
        espeak_spans = [(m.start(), m.end()) for m in _ESPEAK_REGEX.finditer(text)]

        # Временно маскируем фразы eSpeak, чтобы они не триггерили модель
        text_without_espeak_phrases = _ESPEAK_REGEX.sub(" ", text)

        # Игнорируем слова, в которых уже есть ручное ударение '+' или '\u0301'
        remaining_words = {
            w.lower()
            for w in _WORDS_PATTERN.findall(text_without_espeak_phrases)
            if _STRESS_MARK not in w and user_marker not in w
        }

        # Модель вызывается только если в тексте остались "свободные" омографы
        if remaining_words & correction_words:
            try:
                # RUAccent v2 уважает '+', но не видит '\u0301' — подменяем только в копии
                # (длина строки сохраняется 1-в-1, start/end совпадают с исходным text)
                probe_text = (
                    _ACUTE_VOWEL_PATTERN.sub(r"+\1", text)
                    if _STRESS_MARK in text
                    else text
                )
                analysis = accentor.analyze(probe_text)

                out_parts: List[str] = []
                cursor = 0
                for item in analysis:
                    start = item["start"]
                    end = item["end"]
                    if start < cursor:
                        continue

                    orig_word = text[start:end]
                    if user_marker in orig_word or _STRESS_MARK in orig_word:
                        continue
                    if orig_word.lower() not in correction_words:
                        continue
                    if any(
                        start < es_end and end > es_start
                        for es_start, es_end in espeak_spans
                    ):
                        continue

                    stressed_word = item["out"]
                    if stressed_word != orig_word:
                        out_parts.append(text[cursor:start])
                        out_parts.append(stressed_word)
                        cursor = end

                if cursor > 0:
                    out_parts.append(text[cursor:])
                    current_text = "".join(out_parts)
            except Exception as e:
                failed = True
                _LOGGER.debug(f"[{_ts()}] RUAccent error: {e}")
        else:
            bypassed = True

    # --- 2. РАСКРЫТИЕ ПОЛЬЗОВАТЕЛЬСКОГО МАРКЕРА '+' (ВЫСШИЙ ПРИОРИТЕТ) ---
    if user_marker in current_text:
        parts = _SPLIT_PATTERN.split(current_text)
        final_unicode_parts = []

        for part in parts:
            if (
                not part
                or part.isspace()
                or any(c in _PUNCTUATION for c in part if not c.isalnum())
            ):
                final_unicode_parts.append(part)
                continue

            if user_marker in part:
                processed_word = _USER_STRESS_PATTERN.sub(
                    lambda m: m.group(1) if m.group(1) in "ёЁ" else m.group(1) + _STRESS_MARK,
                    part,
                )
                final_unicode_parts.append(processed_word)
            else:
                final_unicode_parts.append(part)
        result = "".join(final_unicode_parts)
    else:
        result = current_text.replace(user_marker, "")

    if bypassed:
        if result != text:
            _LOGGER.debug(f"[{_ts()}] [STR] bypass: {result}")
        else:
            _LOGGER.debug(f"[{_ts()}] [STR] bypass")
    elif result != text:
        _LOGGER.debug(f"[{_ts()}] [STR] {result}")
    elif accentor and correction_words and not failed:
        _LOGGER.debug(f"[{_ts()}] [STR] no change")

    return result


_VOICES_CACHE: OrderedDict[str, PiperVoice] = OrderedDict()
_VOICE_LOCK = asyncio.Lock()


class PiperEventHandler(AsyncEventHandler):
    def __init__(
        self,
        wyoming_info: Info,
        cli_args: argparse.Namespace,
        voices_info: Dict[str, Any],
        accentor: Optional[Any],
        *args,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.cli_args = cli_args
        self.wyoming_info_event = wyoming_info.event()
        self.voices_info = voices_info
        self.accentor = accentor

        self.is_streaming: bool = False
        self.audio_started: bool = False
        self._is_first_sentence_in_event: bool = True

        self.sbd = SentenceBoundaryDetector(emit_break_markers=True)
        self._synthesize: Optional[Synthesize] = None
        self._custom_configs_cache: Dict[str, dict] = {}

        self.eng_normalizer = None
        self.rus_normalizer = None

        if not cli_args.no_normalization:
            if ENG_AVAILABLE:
                self.eng_normalizer = EnglishNormalizer()
            if RUS_AVAILABLE:
                self.rus_normalizer = RussianNormalizer(use_yo=cli_args.yo)

        self._sentence_buffer: List[str] = []
        self._buffer_voice: Optional[Tuple[str, Optional[str]]] = None
        self._last_voice: Optional[Tuple[str, Optional[str]]] = None
        self._buffer_char_limit = 25

    def _get_voice_lang_id(self, voice_name: str) -> str:
        voice_info = self.voices_info.get(voice_name)
        if not voice_info:
            if voice_name not in self._custom_configs_cache:
                try:
                    _, config_path = find_voice(voice_name, self.cli_args.data_dir)
                    with open(config_path, "r", encoding="utf-8") as f:
                        self._custom_configs_cache[voice_name] = json.load(f)
                except Exception:
                    self._custom_configs_cache[voice_name] = {}
            voice_info = self._custom_configs_cache[voice_name]

        return str(
            voice_info.get("espeak", {}).get("voice")
            or voice_info.get("language", {}).get("code")
            or voice_name
        )

    async def _flush_buffer(self, synthesize_obj: Synthesize):
        if not self._sentence_buffer:
            return

        combined_text = " ".join(self._sentence_buffer)
        buf_voice = self._buffer_voice
        if len(self._sentence_buffer) > 1:
            _LOGGER.debug(
                f"[{_ts()}] [BUFFER] Merged {len(self._sentence_buffer)} items, "
                f"total {len(combined_text)} chars"
            )

        self._sentence_buffer = []
        self._buffer_voice = None
        syn_copy = Synthesize(text=combined_text, voice=synthesize_obj.voice)
        await self._handle_synthesize(
            syn_copy,
            send_stop=False,
            break_type=None,
            voice_override=buf_voice,
        )

    async def _process_and_synthesize(self, sentence: str, synthesize_obj: Synthesize):
        # 1. Обработка маркеров структуры текста
        if sentence in ("<PARAGRAPH_BREAK>", "<DIALOGUE_BREAK>"):
            await self._flush_buffer(synthesize_obj)
            b_type = "paragraph" if sentence == "<PARAGRAPH_BREAK>" else "dialogue"
            await self._handle_synthesize(
                synthesize_obj,
                send_stop=False,
                break_type=b_type,
                voice_override=self._last_voice,
            )
            return

        if not sentence.strip():
            return

        # 2. Фикс для Home Assistant
        stripped_sentence = sentence.lstrip()
        if self._is_first_sentence_in_event and stripped_sentence.startswith(("—", "–")):
            await self._handle_synthesize(
                synthesize_obj,
                send_stop=False,
                break_type="dialogue",
                voice_override=self._last_voice,
            )

        self._is_first_sentence_in_event = False

        # 3. Выбор голоса и определение языка
        voice_name = (
            synthesize_obj.voice.name if synthesize_obj.voice else None
        ) or self.cli_args.voice
        voice_speaker = synthesize_obj.voice.speaker if synthesize_obj.voice else None
        if voice_name == self.cli_args.voice:
            voice_speaker = voice_speaker or self.cli_args.speaker

        lang_id = self._get_voice_lang_id(voice_name)
        is_russian = lang_id.lower().startswith("ru")

        if is_russian and self.cli_args.en_voice:
            has_latin = bool(_LATIN_CHECK_PATTERN.search(sentence))
            has_cyrillic = bool(_CYRILLIC_CHECK_PATTERN.search(sentence))

            if has_latin and not has_cyrillic:
                voice_name = self.cli_args.en_voice
                voice_speaker = self.cli_args.en_speaker
                lang_id = self._get_voice_lang_id(voice_name)
                is_russian = False
                _LOGGER.debug(f"[{_ts()}] [EN-ROUTE] -> {voice_name}")
            elif not has_latin and not has_cyrillic and self._last_voice is not None:
                voice_name, voice_speaker = self._last_voice
                lang_id = self._get_voice_lang_id(voice_name)
                is_russian = lang_id.lower().startswith("ru")

        target_voice = (voice_name, voice_speaker)
        self._last_voice = target_voice

        # 4. Нормализация текста
        temp_text = sentence
        _LOGGER.debug(f"[{_ts()}] [RAW] {sentence}")

        if is_russian:
            if self.eng_normalizer and _LATIN_CHECK_PATTERN.search(temp_text):
                transformed = self.eng_normalizer.normalize(temp_text)
                if transformed != temp_text:
                    temp_text = transformed
                    _LOGGER.debug(f"[{_ts()}] [ENG] {temp_text}")

            if self.rus_normalizer:
                transformed = self.rus_normalizer.normalize(temp_text)
                if transformed != temp_text:
                    temp_text = transformed
                    _LOGGER.debug(f"[{_ts()}] [RUS] {temp_text}")

            temp_text = preprocess_text_for_stress(temp_text, self.accentor)

            _LOGGER.debug(f"[{_ts()}] [PREP DONE]")
        else:
            _LOGGER.debug(f"[{_ts()}] [PREP SKIP] Non-Russian voice ({lang_id})")

        # 5. Буферизация предложений
        if self._sentence_buffer and self._buffer_voice != target_voice:
            await self._flush_buffer(synthesize_obj)

        current_buf_len = sum(len(s) for s in self._sentence_buffer)
        new_len = len(temp_text)

        if (current_buf_len + new_len) > self._buffer_char_limit:
            await self._flush_buffer(synthesize_obj)

        self._buffer_voice = target_voice
        self._sentence_buffer.append(temp_text)

        if len(temp_text) >= self._buffer_char_limit:
            await self._flush_buffer(synthesize_obj)

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event(self.wyoming_info_event)
            return True

        try:
            if Synthesize.is_type(event.type):
                if self.is_streaming:
                    return True

                synthesize = Synthesize.from_event(event)
                self.sbd = SentenceBoundaryDetector(emit_break_markers=True)
                self.audio_started = False
                self._sentence_buffer = []
                self._buffer_voice = None
                self._last_voice = None
                self._is_first_sentence_in_event = True

                for sentence in self.sbd.add_chunk(synthesize.text):
                    await self._process_and_synthesize(sentence, synthesize)

                final_sentence = self.sbd.finish()
                if final_sentence:
                    await self._process_and_synthesize(final_sentence, synthesize)

                await self._flush_buffer(synthesize)

                if self.audio_started:
                    await self.write_event(AudioStop().event())
                return True

            if self.cli_args.no_streaming:
                return True

            if SynthesizeStart.is_type(event.type):
                stream_start = SynthesizeStart.from_event(event)
                self.is_streaming = True
                self.audio_started = False
                self.sbd = SentenceBoundaryDetector(emit_break_markers=True)
                self._synthesize = Synthesize(text="", voice=stream_start.voice)
                self._sentence_buffer = []
                self._buffer_voice = None
                self._last_voice = None
                self._is_first_sentence_in_event = True
                return True

            if SynthesizeChunk.is_type(event.type):
                assert self._synthesize is not None
                stream_chunk = SynthesizeChunk.from_event(event)
                for sentence in self.sbd.add_chunk(stream_chunk.text):
                    await self._process_and_synthesize(sentence, self._synthesize)
                return True

            if SynthesizeStop.is_type(event.type):
                assert self._synthesize is not None
                final_sentence = self.sbd.finish()
                if final_sentence:
                    await self._process_and_synthesize(final_sentence, self._synthesize)

                await self._flush_buffer(self._synthesize)

                if self.audio_started:
                    await self.write_event(AudioStop().event())
                await self.write_event(SynthesizeStopped().event())

                self.is_streaming = False
                self.audio_started = False
                self._buffer_voice = None
                self._last_voice = None
                return True

            return True

        except VoiceNotFoundError as err:
            self.is_streaming = False
            self.audio_started = False
            self._sentence_buffer = []
            self._buffer_voice = None
            self._last_voice = None
            _LOGGER.error(f"Voice not found: {err}")
            await self.write_event(
                Error(text=f"Voice not found: {err}", code="voice_not_found").event()
            )
            return True

        except Exception as err:
            await self.write_event(
                Error(text=str(err), code=err.__class__.__name__).event()
            )
            raise err

    async def _handle_synthesize(
        self,
        synthesize: Synthesize,
        send_stop: bool = True,
        break_type: Optional[str] = None,
        voice_override: Optional[Tuple[str, Optional[str]]] = None,
    ) -> bool:
        global _VOICES_CACHE

        if not break_type:
            text = " ".join(synthesize.text.strip().splitlines())
            if not text:
                return True
            _LOGGER.debug(f"[{_ts()}] Synth: {text}")

            if self.cli_args.auto_punctuation and text:
                if not any(text.endswith(p) for p in self.cli_args.auto_punctuation):
                    text += self.cli_args.auto_punctuation[0]

        # Получаем имя и спикера
        if voice_override is not None:
            voice_name, voice_speaker = voice_override
        else:
            voice_name, voice_speaker = (
                (synthesize.voice.name, synthesize.voice.speaker)
                if synthesize.voice
                else (None, None)
            )
            voice_name = voice_name or self.cli_args.voice

            if voice_name == self.cli_args.voice:
                voice_speaker = voice_speaker or self.cli_args.speaker

        assert voice_name is not None
        raw_voice_name = voice_name
        voice_name = self.voices_info.get(voice_name, {}).get("key", voice_name)
        en_voice_key = (
            self.voices_info.get(self.cli_args.en_voice, {}).get(
                "key", self.cli_args.en_voice
            )
            if self.cli_args.en_voice
            else None
        )

        async with _VOICE_LOCK:
            if voice_name in _VOICES_CACHE:
                voice = _VOICES_CACHE.pop(voice_name)
                _VOICES_CACHE[voice_name] = voice
                if not break_type:
                    _LOGGER.debug(f"[{_ts()}] Voice '{voice_name}' in cache.")
            else:
                _LOGGER.debug(f"[{_ts()}] Loading voice: {voice_name}")
                ensure_voice_exists(
                    voice_name,
                    self.cli_args.data_dir,
                    self.cli_args.download_dir,
                    self.voices_info,
                )
                model_path, config_path = find_voice(voice_name, self.cli_args.data_dir)
                voice = PiperVoice.load(
                    model_path, config_path, use_cuda=self.cli_args.use_cuda
                )

                if not self.cli_args.use_cuda:
                    model_path_obj = Path(model_path)
                    if (
                        self.cli_args.decoder_backend in ("npu", "gpu")
                        and OV_AVAILABLE
                        and attach_hybrid_decoder is not None
                    ):
                        try:
                            attach_hybrid_decoder(
                                voice,
                                model_path_obj,
                                backend=self.cli_args.decoder_backend,
                                tile_frames=self.cli_args.ov_tile_frames,
                                overlap_frames=self.cli_args.ov_overlap_frames,
                                no_spin=self.cli_args.ort_no_spin,
                            )
                        except Exception as e:
                            _LOGGER.warning(
                                f"[{_ts()}] OpenVINO {self.cli_args.decoder_backend.upper()} "
                                f"failed for '{voice_name}' ({e}). Falling back to ORT CPU."
                            )
                            if self.cli_args.ort_no_spin and apply_ort_no_spin is not None:
                                apply_ort_no_spin(voice, model_path_obj)
                    elif self.cli_args.ort_no_spin and apply_ort_no_spin is not None:
                        apply_ort_no_spin(voice, model_path_obj)

                _VOICES_CACHE[voice_name] = voice
                _LOGGER.debug(f"[{_ts()}] Model loaded.")

                while len(_VOICES_CACHE) > max(1, self.cli_args.max_cached_voices):
                    old_v, _ = _VOICES_CACHE.popitem(last=False)
                    _LOGGER.debug(f"[{_ts()}] Evicted '{old_v}' from cache.")

            rate, width, channels = voice.config.sample_rate, 2, 1

            # --- ОБРАБОТКА МАРКЕРОВ ПАУЗ ---
            if break_type:
                if not self.audio_started:
                    await self.write_event(
                        AudioStart(rate=rate, width=width, channels=channels).event()
                    )
                    self.audio_started = True

                if self.cli_args.sentence_silence > 0:
                    multiplier = 1.5 if break_type == "paragraph" else 0.7
                    log_tag = f"[{break_type.upper()}]"

                    silence_sec = self.cli_args.sentence_silence * multiplier
                    silence_bytes = b"\x00" * (
                        int(rate * silence_sec) * width * channels
                    )

                    if silence_bytes:
                        _LOGGER.debug(f"[{_ts()}] {log_tag} +{silence_sec:.2g}s added")
                        await self.write_event(
                            AudioChunk(
                                audio=silence_bytes,
                                rate=rate,
                                width=width,
                                channels=channels,
                            ).event()
                        )

                if send_stop:
                    await self.write_event(AudioStop().event())
                return True

            # --- СИНТЕЗ ТЕКСТА ---
            syn_config = SynthesisConfig(
                length_scale=self.cli_args.length_scale,
                noise_scale=self.cli_args.noise_scale,
                noise_w_scale=self.cli_args.noise_w_scale,
            )

            if voice_speaker is not None:
                syn_config.speaker_id = voice.config.speaker_id_map.get(voice_speaker)
                if syn_config.speaker_id is None:
                    try:
                        syn_config.speaker_id = int(voice_speaker)
                    except (ValueError, TypeError):
                        pass

            if not self.audio_started:
                is_ru_voice = (
                    voice_name != en_voice_key
                    and self._get_voice_lang_id(raw_voice_name)
                    .lower()
                    .startswith("ru")
                )
                if is_ru_voice:
                    try:
                        for _ in voice.synthesize("о́о́о́о́о́о́м", syn_config):
                            pass
                        _LOGGER.debug(f"[{_ts()}] [WARM-UP]")
                    except Exception:
                        pass

                await self.write_event(
                    AudioStart(rate=rate, width=width, channels=channels).event()
                )
                self.audio_started = True

            # Замер производительности
            start_synth_time = time.perf_counter()
            total_audio_bytes = 0

            for chunk in voice.synthesize(text, syn_config):
                chunk_bytes = chunk.audio_int16_bytes
                total_audio_bytes += len(chunk_bytes)
                await self.write_event(
                    AudioChunk(
                        audio=chunk_bytes,
                        rate=rate,
                        width=width,
                        channels=channels,
                    ).event()
                )

            # Расчет метрик
            synth_duration = time.perf_counter() - start_synth_time
            audio_duration = total_audio_bytes / (rate * width * channels)
            rtfx = (audio_duration / synth_duration) if synth_duration > 0 else 0.0

            # --- СТАНДАРТНАЯ ПАУЗА ПОСЛЕ ТЕКСТА ---
            if self.cli_args.sentence_silence > 0:
                silence_sec = random.uniform(
                    self.cli_args.sentence_silence * 0.6, self.cli_args.sentence_silence
                )
                silence_bytes = b"\x00" * (int(rate * silence_sec) * width * channels)

                if silence_bytes:
                    _LOGGER.debug(f"[{_ts()}] [SILENCE] {silence_sec:.2f}s")
                    await self.write_event(
                        AudioChunk(
                            audio=silence_bytes,
                            rate=rate,
                            width=width,
                            channels=channels,
                        ).event()
                    )

            # Итоговый лог с RTFx
            if audio_duration > 0:
                _LOGGER.debug(
                    f"[{_ts()}] [DONE] Audio {audio_duration:.2f}s | "
                    f"Synth {synth_duration:.3f}s | RTFx {rtfx:.1f}x"
                )
            else:
                _LOGGER.debug(f"[{_ts()}] [DONE]")

        if send_stop:
            await self.write_event(AudioStop().event())

        return True