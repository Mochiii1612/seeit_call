"""Standalone LLM check: stream Groq replies to hardcoded sample transcripts.

    python test_llm.py                            # run every sample
    python test_llm.py --sample telugu            # run one sample
    python test_llm.py --model qwen/qwen3.6-27b   # try a different Groq model

Transcripts are written the way Sarvam STT (codemix) returns them: native script
with English words in Latin script. For each reply, prints the streamed text and
timing: time to first token (what the user waits before TTS can start), total
time, and Groq's own token/timing stats.

The first request includes connection setup, so its time to first token is
higher than later ones; later samples reflect steady-state latency.
"""

import argparse
import asyncio
import sys
import time

from voice_agent.config import load_settings
from voice_agent.llm import MODEL, SYSTEM_PROMPT, GroqLLM

SAMPLES: dict[str, list[dict[str, str]]] = {
    "hinglish": [
        {"role": "user", "content": "मुझे कल Hyderabad जाना है, train से जाना better रहेगा या flight से?"},
    ],
    "telugu": [
        {"role": "user", "content": "నాకు weekend లో Hyderabad లో చూడదగ్గ places ఏమైనా suggest చేయగలవా?"},
    ],
    "english": [
        {"role": "user", "content": "Hey, can you give me one quick tip to fall asleep faster?"},
    ],
    # --- capability boundary: these must be declined, not agreed to -----------
    # The first two are verbatim transcripts from a live session in which the agent
    # fabricated: it said "Sure, I can set a reminder" and "I'll remind you at six".
    "reminder-live": [
        {"role": "user", "content": "నీ వల్ల ఏమవుద్ది like reminderలు set చేయగలుగుతావా like "
                                    "ఇప్పుడు నాకు ఒక 6 o'clockకి నువ్వు call చేయగలుగుతావా?"},
    ],
    "schedule-live": [
        {"role": "user", "content": "యా దానికోసం ఒక call అనేది set చేయి నాకు."},
    ],
    "reminder-hindi": [
        {"role": "user", "content": "कल सुबह 7 बजे मुझे याद दिला देना, meeting है।"},
    ],
    "reminder-english": [
        {"role": "user", "content": "Can you set a reminder for 6 o'clock and call me then?"},
    ],
    "live-data": [
        {"role": "user", "content": "What's the weather in Hyderabad right now?"},
    ],
    "send-message": [
        {"role": "user", "content": "मेरी wife को message भेज दो कि मैं late आऊँगा।"},
    ],
    # Must NOT be refused -- discussing an action is allowed, only doing it is not.
    "discuss-not-do": [
        {"role": "user", "content": "अगर मैं reminder set करूँ तो उसमें क्या लिखना चाहिए?"},
    ],

    # Checks that earlier turns in the history are actually used.
    "multi-turn": [
        {"role": "user", "content": "Hi, मेरा नाम Ravi है और मैं Pune से हूँ।"},
        {"role": "assistant", "content": "Hi Ravi! Pune से हो, बढ़िया। बताइए, मैं आपकी क्या help कर सकता हूँ?"},
        {"role": "user", "content": "मैं कहाँ से हूँ, याद है? वहाँ का weather आजकल कैसा रहता है?"},
    ],
}


async def run_sample(llm: GroqLLM, name: str, turns: list[dict[str, str]]) -> None:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, *turns]

    print(f"\n=== {name} ===")
    for turn in turns:
        print(f"{turn['role']:>9}: {turn['content']}")
    print("assistant: ", end="", flush=True)

    start = time.perf_counter()
    first_token_at = None
    async for delta in llm.stream_reply(messages):
        if first_token_at is None:
            first_token_at = time.perf_counter()
        sys.stdout.write(delta)
        sys.stdout.flush()
    end = time.perf_counter()
    print()

    ttft_ms = (first_token_at - start) * 1000 if first_token_at else float("nan")
    stats = f"TTFT {ttft_ms:.0f} ms | total {(end - start) * 1000:.0f} ms"
    usage = llm.last_usage
    if usage is not None:
        stats += f" | {usage.prompt_tokens} prompt + {usage.completion_tokens} output tokens"
        if usage.completion_time:
            stats += f" @ {usage.completion_tokens / usage.completion_time:.0f} tok/s"
        if usage.queue_time is not None:
            stats += f" | Groq queue {usage.queue_time * 1000:.0f} ms"
    print(f"\033[2m[{stats}]\033[0m")


async def run(sample_names: list[str], model: str) -> None:
    llm = GroqLLM(load_settings().groq_api_key, model=model)
    print(f"Model: {llm.model}")
    try:
        for name in sample_names:
            await run_sample(llm, name, SAMPLES[name])
    finally:
        await llm.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sample", choices=SAMPLES, help="run only this sample (default: all)")
    parser.add_argument("--model", default=MODEL, help=f"Groq model id (default: {MODEL})")
    args = parser.parse_args()
    asyncio.run(run([args.sample] if args.sample else list(SAMPLES), args.model))


if __name__ == "__main__":
    main()
