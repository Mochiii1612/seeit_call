"""Loads settings from the environment (.env). The only place API keys are read."""

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

REQUIRED_KEYS = ("SARVAM_API_KEY", "GROQ_API_KEY")  # plus CARTESIA_API_KEY when TTS_BACKEND=cartesia
TTS_BACKENDS = ("cartesia", "sarvam")
LLM_PROVIDERS = ("groq", "sarvam")  # voice_agent/llm.py PROVIDERS
LLM_TEMPERATURE_RANGE = (0.0, 2.0)


@dataclass(frozen=True)
class Settings:
    sarvam_api_key: str
    groq_api_key: str
    cartesia_api_key: str
    # Which text-to-speech service speaks the replies (voice_agent/tts_backend.py).
    tts_backend: str = "cartesia"
    sarvam_tts_speaker: str = "priya"
    sarvam_tts_pace: float = 1.0
    sarvam_tts_temperature: float | None = None  # None: Sarvam's default
    sarvam_tts_pauses: str = "tight"
    # How a Cartesia voice's pauses are shaped (voice_agent/tts.py): "tight" (the default, as
    # Bulbul's), "natural", or "off" for Cartesia's own pauses untouched, as before 9 Dec 2026.
    cartesia_tts_pauses: str = "tight"
    # Web search for the phone agent (voice_agent/search.py). Optional: empty means the agent
    # is never offered the search tool.
    tavily_api_key: str = field(default="", repr=False)
    # Who writes the replies (voice_agent/llm.py make_llm): LLM_PROVIDER in .env, "groq" (the
    # default) or "sarvam", and LLM_MODEL, the model; empty means the provider's default,
    # openai/gpt-oss-120b on Groq, qwen38-27b on Sarvam. LLM_TEMPERATURE: empty means the
    # provider's default, 0.7 on Groq, 0.3 on Sarvam (voice_agent/llm.py DEFAULT_TEMPERATURES).
    llm_model: str = ""
    llm_provider: str = "groq"
    llm_temperature: float | None = None


def configured_tts_backend() -> str:
    """TTS_BACKEND from .env or the environment: "cartesia" (default) or "sarvam"."""
    load_dotenv()
    backend = (os.getenv("TTS_BACKEND") or "cartesia").strip().lower()
    if backend not in TTS_BACKENDS:
        raise RuntimeError(f"TTS_BACKEND={backend!r} is not one of {', '.join(TTS_BACKENDS)}.")
    return backend


def load_settings() -> Settings:
    load_dotenv()
    backend = configured_tts_backend()
    required = REQUIRED_KEYS + (("CARTESIA_API_KEY",) if backend == "cartesia" else ())
    missing = [k for k in required if not os.getenv(k)]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}. "
            "Copy .env.example to .env and fill them in."
        )
    return Settings(
        sarvam_api_key=os.environ["SARVAM_API_KEY"],
        groq_api_key=os.environ["GROQ_API_KEY"],
        cartesia_api_key=os.getenv("CARTESIA_API_KEY", ""),
        tts_backend=backend,
        sarvam_tts_speaker=(os.getenv("SARVAM_TTS_SPEAKER") or "priya").strip().lower(),
        sarvam_tts_pace=_number("SARVAM_TTS_PACE", 1.0),
        sarvam_tts_temperature=_number("SARVAM_TTS_TEMPERATURE", None),
        sarvam_tts_pauses=(os.getenv("SARVAM_TTS_PAUSES") or "tight").strip().lower(),
        cartesia_tts_pauses=(os.getenv("CARTESIA_TTS_PAUSES") or "tight").strip().lower(),
        tavily_api_key=(os.getenv("TAVILY_API_KEY") or "").strip(),
        llm_model=(os.getenv("LLM_MODEL") or "").strip(),
        llm_provider=configured_llm_provider(),
        llm_temperature=configured_llm_temperature(),
    )


def configured_llm_provider() -> str:
    """LLM_PROVIDER from .env or the environment: "groq" (default) or "sarvam"."""
    provider = (os.getenv("LLM_PROVIDER") or "groq").strip().lower()
    if provider not in LLM_PROVIDERS:
        raise RuntimeError(f"LLM_PROVIDER={provider!r} is not one of {', '.join(LLM_PROVIDERS)}.")
    return provider


def configured_llm_temperature() -> float | None:
    """LLM_TEMPERATURE from .env or the environment, 0-2; None (unset) for the provider's default."""
    temperature = _number("LLM_TEMPERATURE", None)
    low, high = LLM_TEMPERATURE_RANGE
    if temperature is not None and not low <= temperature <= high:
        raise RuntimeError(f"LLM_TEMPERATURE={temperature:g} is outside {low:g}-{high:g}.")
    return temperature


def _number(name: str, default: float | None) -> float | None:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise RuntimeError(f"{name}={raw!r} is not a number.") from None


EXOTEL_REQUIRED_KEYS = ("EXOTEL_ACCOUNT_SID", "EXOTEL_API_KEY", "EXOTEL_API_TOKEN")


@dataclass(frozen=True)
class ExotelSettings:
    account_sid: str
    api_key: str = field(repr=False)
    api_token: str = field(repr=False)
    api_domain: str = "api.exotel.com"
    phone_number: str = ""
    stream_secret: str = field(default="", repr=False)


def load_exotel_settings() -> ExotelSettings:
    """Exotel is loaded separately so the local mic/speaker pipeline does not need it."""
    load_dotenv()
    missing = [k for k in EXOTEL_REQUIRED_KEYS if not os.getenv(k)]
    if missing:
        raise RuntimeError(
            f"Missing Exotel environment variables: {', '.join(missing)}. See .env.example."
        )
    return ExotelSettings(
        account_sid=os.environ["EXOTEL_ACCOUNT_SID"],
        api_key=os.environ["EXOTEL_API_KEY"],
        api_token=os.environ["EXOTEL_API_TOKEN"],
        api_domain=os.getenv("EXOTEL_API_DOMAIN") or "api.exotel.com",
        phone_number=os.getenv("EXOTEL_PHONE_NUMBER", ""),
        stream_secret=os.getenv("EXOTEL_STREAM_SECRET", ""),
    )


@dataclass(frozen=True)
class VobizSettings:
    stream_secret: str = field(default="", repr=False)


def load_vobiz_settings() -> VobizSettings:
    """Optional, so an Exotel-only setup needs nothing new. Without VOBIZ_STREAM_SECRET the
    Vobiz answer URL and stream refuse every request."""
    load_dotenv()
    return VobizSettings(stream_secret=(os.getenv("VOBIZ_STREAM_SECRET") or "").strip())
