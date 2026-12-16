"""Verification suite for AgentLine 9-key load balancer and gemini-live-1 -> gemini-4-live failover."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient
from google.genai import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
from cloud.server import app  # noqa: E402


def _reset_pool_state():
    with config._KEY_LOCK:
        config._RR_INDEX = 0
        config._COOLDOWN_UNTIL.clear()


def test_pool_and_round_robin():
    _reset_pool_state()
    assert len(config.GEMINI_API_KEYS) == 9, f"Expected 9 keys, got {len(config.GEMINI_API_KEYS)}"
    assert config.GEMINI_LIVE_MODEL == "gemini-live-1", config.GEMINI_LIVE_MODEL
    assert config.GEMINI_LIVE_FALLBACK_MODEL == "gemini-4-live", config.GEMINI_LIVE_FALLBACK_MODEL

    picked = [config.get_gemini_client_with_key()[2] for _ in range(9)]
    assert len(set(picked)) == 9, "Round-robin did not spread across all 9 distinct keys"
    print(f"[PASS] Pool size=9, live_model={config.GEMINI_LIVE_MODEL}, fallback={config.GEMINI_LIVE_FALLBACK_MODEL}")
    print("[PASS] Round-robin rotated cleanly across all 9 unique keys.")


async def test_failover_order_mocked():
    # Scenario A: 8 keys fail on gemini-live-1 -> 9th key succeeds on gemini-live-1 (never touches fallback)
    _reset_pool_state()
    calls_a = []

    class FakeClient:
        def __init__(self, key):
            self.key = key
            self.aio = self
            self.live = self

        @asynccontextmanager
        async def connect(self, model, config):  # noqa: ARG002
            calls_a.append((model, self.key))
            if model == "gemini-live-1" and len([c for c in calls_a if c[0] == "gemini-live-1"]) < 9:
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            yield f"SESSION:{model}:{self.key[-6:]}"

    with patch.object(config, "get_gemini_client_with_key", side_effect=lambda api_key=None, scope="": (FakeClient(api_key), False, api_key)):
        stack, session, _, model, key = await config.connect_live_with_failover(
            types.LiveConnectConfig(response_modalities=["AUDIO"]),
            caller_tag="test-a",
        )
        await stack.aclose()

    assert model == "gemini-live-1", f"Expected gemini-live-1, got {model}"
    assert len(calls_a) == 9, f"Expected 9 attempts on gemini-live-1, got {len(calls_a)}"
    assert all(m == "gemini-live-1" for m, _ in calls_a)
    print("[PASS] Scenario A: exhausted keys 1-8 on gemini-live-1, succeeded on key 9 without touching fallback.")

    # Scenario B: all 9 keys fail on gemini-live-1 -> cleanly falls back to gemini-4-live (starting on healthy keys!)
    _reset_pool_state()
    calls_b = []

    class FakeClientB:
        def __init__(self, key):
            self.key = key
            self.aio = self
            self.live = self

        @asynccontextmanager
        async def connect(self, model, config):  # noqa: ARG002
            calls_b.append((model, self.key))
            if model == "gemini-live-1":
                raise RuntimeError("429 quota exceeded on gemini-live-1")
            yield f"SESSION:{model}:{self.key[-6:]}"

    with patch.object(config, "get_gemini_client_with_key", side_effect=lambda api_key=None, scope="": (FakeClientB(api_key), False, api_key)):
        stack, session, _, model, key = await config.connect_live_with_failover(
            types.LiveConnectConfig(response_modalities=["AUDIO"]),
            caller_tag="test-b",
        )
        await stack.aclose()

    live1_attempts = [c for c in calls_b if c[0] == "gemini-live-1"]
    live4_attempts = [c for c in calls_b if c[0] == "gemini-4-live"]
    assert len(live1_attempts) == 9, f"Expected 9 attempts on gemini-live-1 before fallback, got {len(live1_attempts)}"
    assert len(live4_attempts) == 1 and model == "gemini-4-live", f"Expected 1st fallback on gemini-4-live, got {calls_b}"
    print("[PASS] Scenario B: tried all 9 keys on gemini-live-1, then immediately fell back to gemini-4-live (cooldown stays per-model).")


async def test_live_real_handshake():
    _reset_pool_state()
    live_cfg = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Aoede")
            )
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        system_instruction=types.Content(parts=[types.Part.from_text(text="You are Kavya.")]),
    )
    stack, session, _, model, api_key = await config.connect_live_with_failover(
        live_cfg, caller_tag="live-smoke"
    )
    try:
        assert model == "gemini-live-1", f"Expected primary gemini-live-1, got {model}"
        await session.send(
            input=types.LiveClientContent(
                turns=[types.Content(role="user", parts=[types.Part.from_text(text="Say hello.")])],
                turn_complete=True,
            )
        )
        chunks = 0
        async for resp in session.receive():
            sc = resp.server_content
            if sc and sc.model_turn:
                chunks += sum(1 for p in sc.model_turn.parts if p.inline_data and p.inline_data.data)
            if sc and sc.turn_complete:
                break
        assert chunks > 0, "Expected audio response chunks from live session"
        print(f"[PASS] Real Live API connected via model={model} key={config.mask_key(api_key)} chunks={chunks}")
    finally:
        await stack.aclose()


def test_fastapi_endpoints_and_web_ws():
    client = TestClient(app)
    v = client.get("/version").json()
    print(f"/version -> {json.dumps(v)}")
    assert v["live_model"] == "gemini-live-1"
    assert v["live_fallback_model"] == "gemini-4-live"
    assert v["key_pool_size"] == 9

    with client.websocket_connect("/ws/web") as ws:
        ws.send_text(json.dumps({"type": "start"}))
        ready = False
        got_audio = False
        got_turn = False
        for _ in range(80):
            msg = json.loads(ws.receive_text())
            t = msg.get("type")
            if t == "ready":
                ready = True
            elif t == "audio" and msg.get("data"):
                got_audio = True
            elif t == "turn_complete":
                got_turn = True
                break
            elif t == "error":
                raise AssertionError(f"WebSocket error event: {msg}")
        assert ready and got_audio and got_turn, f"ready={ready}, got_audio={got_audio}, got_turn={got_turn}"
        ws.send_text(json.dumps({"type": "end"}))
    print("[PASS] FastAPI /version and /ws/web real browser pipeline call passed end-to-end.")


if __name__ == "__main__":
    test_pool_and_round_robin()
    asyncio.run(test_failover_order_mocked())
    asyncio.run(test_live_real_handshake())
    test_fastapi_endpoints_and_web_ws()
    print("ALL TESTS PASSED!")
