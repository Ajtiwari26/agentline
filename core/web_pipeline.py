"""
WebVoicePipeline — Gemini Live pipeline for the DeployMate website widget.

Differences from the Exotel VoicePipeline:
- Audio in is 16 kHz PCM16 straight from the browser (no 8 kHz resampling).
- Audio out is forwarded as raw 24 kHz PCM16 (the browser schedules playback).
- Echo is handled by the browser's echoCancellation, so no dB mic-gating here.
- Input/output transcription is enabled and streamed to the browser as JSON
  events so the widget can render a live transcript.
- Tools: save_lead + send_details_email (DeployMate-branded, see
  tools/website_tools.py). Leads land in the DeployMate site's MongoDB tagged
  "website inbound agent lead".
"""

import os
import sys
import json
import uuid
import asyncio
import logging
import time
from typing import Callable, Coroutine, Any

from google.genai import types

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
from core.web_prompts import build_website_prompt
from core.transliteration import devanagari_to_english
from tools.website_tools import (
    send_website_email,
    save_website_lead,
    attach_transcript_to_lead,
)

logger = logging.getLogger(__name__)

MAX_CALL_SECONDS = 360  # hard cap per demo call to protect the Vertex bill

WEB_TOOL_DECLARATIONS = [
    types.FunctionDeclaration(
        name="save_lead",
        behavior="BLOCKING",
        description=(
            "Saves or updates the caller's details as a lead in DeployMate's CRM. "
            "Call this as soon as you learn ANY new detail (name, company, phone, requirement, interest). "
            "Calling it again updates the same lead with the new details."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "name": types.Schema(type="STRING", description="Caller's name if shared."),
                "email": types.Schema(type="STRING", description="Caller's email if shared and confirmed."),
                "phone": types.Schema(type="STRING", description="Caller's phone number if shared."),
                "company": types.Schema(type="STRING", description="Company/business name if shared."),
                "requirement": types.Schema(type="STRING", description="One-line English summary of what they need."),
                "interest_level": types.Schema(type="STRING", description="'hot', 'warm' or 'cold'."),
                "language": types.Schema(type="STRING", description="Language the caller is speaking (e.g. 'hindi', 'english')."),
            },
            required=["interest_level"],
        ),
    ),
    types.FunctionDeclaration(
        name="send_details_email",
        behavior="BLOCKING",
        description=(
            "Sends the DeployMate services brief email to the caller. CRITICAL: only call AFTER the caller "
            "has verbally confirmed the letter-by-letter spelling of the complete email address via the email capture protocol."
        ),
        parameters=types.Schema(
            type="OBJECT",
            properties={
                "to_email": types.Schema(type="STRING", description="Confirmed recipient email address."),
                "name": types.Schema(type="STRING", description="Caller's name for the greeting."),
                "personal_note": types.Schema(
                    type="STRING",
                    description="2-4 warm sentences IN THE CALLER'S LANGUAGE summarizing the call and what DeployMate proposes for them.",
                ),
                "requirement": types.Schema(type="STRING", description="One-line English summary of their requirement."),
            },
            required=["to_email"],
        ),
    ),
]


class WebVoicePipeline:
    def __init__(self, send_event: Callable[[dict], Coroutine[Any, Any, None]]):
        """
        Args:
            send_event: async callback that delivers a JSON-serializable event
                        dict to the browser WebSocket.
        """
        self.send_event = send_event
        self.session_id = uuid.uuid4().hex[:16]
        self.system_prompt = build_website_prompt(getattr(config, "AGENT_NAME", "Kavya"))
        self.client = None
        self.is_vertex = False
        self.api_key = ""
        self.model_name = getattr(config, "GEMINI_LIVE_MODEL", "gemini-live-1")

        self.exit_stack = None
        self.session = None
        self.stt_session = None
        self.receiver_task = None
        self.stt_task = None
        self.active = True
        self.started_at = time.monotonic()
        self.transcript_log = []
        self.tool_call_counts = {}
        self.sent_emails = set()
        self.lead_saved = False
        # Partial transcription accumulators (flushed on turn boundaries)
        self._pending_user_text = ""
        self._pending_agent_text = ""

    async def start(self):
        logger.info(f"[web:{self.session_id}] starting Gemini Live web pipeline (model={self.model_name})")
        live_config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=getattr(config, "GEMINI_LIVE_VOICE", "Aoede")
                    )
                )
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    disabled=False,
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                    prefix_padding_ms=100,
                    silence_duration_ms=500,
                )
            ),
            system_instruction=types.Content(
                parts=[types.Part.from_text(text=self.system_prompt)]
            ),
            tools=[types.Tool(function_declarations=WEB_TOOL_DECLARATIONS)],
        )

        try:
            (
                self.exit_stack,
                self.session,
                self.client,
                self.model_name,
                self.api_key,
            ) = await config.connect_live_with_failover(
                live_config,
                caller_tag=f"web:{self.session_id}",
            )
            logger.info(
                f"[web:{self.session_id}] Gemini Live session connected "
                f"(model={self.model_name}, key={config.mask_key(self.api_key)})"
            )
            self.receiver_task = asyncio.create_task(self._receive_loop())

            # Connect gemini-3.5-transcribe-live in parallel for low-latency real-time interim STT
            try:
                stt_config = types.LiveConnectConfig(
                    response_modalities=["TEXT"],
                    input_audio_transcription=types.AudioTranscriptionConfig(),
                )
                self.stt_session = await self.exit_stack.enter_async_context(
                    self.client.aio.live.connect(model="gemini-3.5-transcribe-live", config=stt_config)
                )
                self.stt_task = asyncio.create_task(self._stt_receive_loop())
                logger.info(f"[web:{self.session_id}] gemini-3.5-transcribe-live connected for real-time interim STT")
            except Exception as stt_err:
                logger.warning(f"[web:{self.session_id}] gemini-3.5-transcribe-live unavailable ({stt_err}), using agent STT fallback")
                self.stt_session = None

            # Make the agent speak first, like a receptionist picking up the phone.
            await self.session.send(
                input=types.LiveClientContent(
                    turns=[types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=(
                            "A visitor just called DeployMate's website line and the call connected. "
                            "Greet them now IN HINDI exactly in this spirit, warm and short: "
                            "\"Namaste! DeployMate mein aapka swagat hai. Main Kavya hoon, aapki AI receptionist. "
                            "Bataiye, main aapki kaise madad kar sakti hoon?\""
                        ))]
                    )],
                    turn_complete=True,
                )
            )
            await self.send_event({"type": "ready"})
            return True
        except Exception as e:
            logger.error(f"[web:{self.session_id}] failed to connect to Gemini Live: {e}")
            self.active = False
            await self.send_event({"type": "error", "message": "Could not connect the AI line. Please try again."})
            return False

    def seconds_left(self) -> float:
        return MAX_CALL_SECONDS - (time.monotonic() - self.started_at)

    async def handle_incoming_audio(self, pcm_16k: bytes):
        """Browser sends 16 kHz mono PCM16 — forward straight to Gemini."""
        if not self.active or not self.session:
            return
        blob = types.Blob(data=pcm_16k, mime_type="audio/pcm;rate=16000")
        try:
            if hasattr(self.session, "send_realtime_input"):
                await self.session.send_realtime_input(audio=blob)
            else:
                await self.session.send(input=types.LiveClientRealtimeInput(audio=blob))
        except Exception as e:
            logger.error(f"[web:{self.session_id}] error sending audio to Gemini: {e}")

        if self.stt_session and self.active:
            try:
                if hasattr(self.stt_session, "send_realtime_input"):
                    await self.stt_session.send_realtime_input(audio=blob)
                else:
                    await self.stt_session.send(input=types.LiveClientRealtimeInput(audio=blob))
            except Exception as e:
                logger.debug(f"[web:{self.session_id}] error sending audio to STT session: {e}")

    async def handle_incoming_text(self, text: str):
        """Optional text channel (used by automated tests and as an accessibility fallback)."""
        if not self.active or not self.session or not text.strip():
            return
        self.transcript_log.append({"sender": "user", "text": text.strip()})
        try:
            if hasattr(self.session, "send_realtime_input"):
                await self.session.send_realtime_input(text=text.strip())
            else:
                await self.session.send(input=types.LiveClientRealtimeInput(text=text.strip()))
        except Exception as e:
            logger.error(f"[web:{self.session_id}] error sending realtime text to Gemini: {e}")

    def _commit_user_text(self, text: str):
        clean = devanagari_to_english(text).strip()
        if not clean:
            return
        if self.transcript_log and self.transcript_log[-1].get("sender") == "user":
            last_text = self.transcript_log[-1].get("text", "")
            if clean == last_text:
                return
            if clean.startswith(last_text) or last_text in clean:
                self.transcript_log[-1]["text"] = clean
                return
            if clean in last_text:
                return
            self.transcript_log[-1]["text"] = f"{last_text} {clean}".strip()
        else:
            self.transcript_log.append({"sender": "user", "text": clean})

    async def _flush_user_text(self):
        clean = devanagari_to_english(self._pending_user_text).strip()
        if clean:
            self._commit_user_text(clean)
            self._pending_user_text = ""

    async def _flush_agent_text(self):
        clean = devanagari_to_english(self._pending_agent_text).strip()
        if clean:
            if self.transcript_log and self.transcript_log[-1].get("sender") == "assistant":
                last_text = self.transcript_log[-1].get("text", "")
                if clean == last_text:
                    self._pending_agent_text = ""
                    return
                if clean.startswith(last_text) or last_text in clean:
                    self.transcript_log[-1]["text"] = clean
                    self._pending_agent_text = ""
                    return
            self.transcript_log.append({"sender": "assistant", "text": clean})
            self._pending_agent_text = ""

    async def _stt_receive_loop(self):
        """Streams real-time interim user speech hypotheses from gemini-3.5-transcribe-live."""
        logger.info(f"[web:{self.session_id}] gemini-3.5-transcribe-live receiver started")
        try:
            while self.active and self.stt_session:
                async for response in self.stt_session.receive():
                    if not self.active:
                        break
                    try:
                        sc = response.server_content
                        if sc:
                            if sc.interim_input_transcription and sc.interim_input_transcription.text:
                                interim_text = devanagari_to_english(sc.interim_input_transcription.text).strip()
                                if interim_text:
                                    self._pending_user_text = interim_text
                                    await self.send_event({
                                        "type": "transcript", "role": "caller",
                                        "text": interim_text, "final": False,
                                    })
                    except Exception as e:
                        logger.error(f"[web:{self.session_id}] STT payload error: {e}")
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[web:{self.session_id}] STT receive loop ended with error: {e}")
        logger.info(f"[web:{self.session_id}] STT receiver loop exited")

    async def _receive_loop(self):
        import base64
        logger.info(f"[web:{self.session_id}] receiver loop started")
        try:
            while self.active:
                async for response in self.session.receive():
                    if not self.active:
                        break
                    try:
                        sc = response.server_content
                        if sc:
                            if sc.interrupted:
                                await self._flush_agent_text()
                                await self.send_event({"type": "interrupted"})
                                continue

                            if sc.interim_input_transcription and sc.interim_input_transcription.text:
                                interim_text = devanagari_to_english(sc.interim_input_transcription.text).strip()
                                if interim_text:
                                    self._pending_user_text = interim_text
                                    await self.send_event({
                                        "type": "transcript", "role": "caller",
                                        "text": interim_text, "final": False,
                                    })

                            if sc.input_transcription and sc.input_transcription.text:
                                user_text = devanagari_to_english(sc.input_transcription.text).strip()
                                if user_text:
                                    self._pending_user_text = user_text
                                    await self.send_event({
                                        "type": "transcript", "role": "caller",
                                        "text": user_text, "final": False,
                                    })

                            if sc.output_transcription and sc.output_transcription.text:
                                # Agent started answering → the caller's turn is over.
                                if self._pending_user_text.strip():
                                    final_caller = devanagari_to_english(self._pending_user_text).strip()
                                    await self.send_event({
                                        "type": "transcript", "role": "caller",
                                        "text": final_caller, "final": True,
                                    })
                                    await self._flush_user_text()
                                clean_agent_piece = devanagari_to_english(sc.output_transcription.text)
                                self._pending_agent_text += clean_agent_piece
                                await self.send_event({
                                    "type": "transcript", "role": "agent",
                                    "text": self._pending_agent_text.strip(), "final": False,
                                })

                            if sc.model_turn and sc.model_turn.parts:
                                for part in sc.model_turn.parts:
                                    if part.inline_data and part.inline_data.data:
                                        await self.send_event({
                                            "type": "audio",
                                            "data": base64.b64encode(part.inline_data.data).decode("ascii"),
                                        })

                            if sc.turn_complete:
                                if self._pending_agent_text.strip():
                                    await self.send_event({
                                        "type": "transcript", "role": "agent",
                                        "text": self._pending_agent_text.strip(), "final": True,
                                    })
                                await self._flush_agent_text()
                                await self.send_event({"type": "turn_complete"})

                        if response.tool_call:
                            if self._pending_user_text.strip():
                                final_caller = devanagari_to_english(self._pending_user_text).strip()
                                await self.send_event({
                                    "type": "transcript", "role": "caller",
                                    "text": final_caller, "final": True,
                                })
                                await self._flush_user_text()
                            await self._handle_tool_calls(response.tool_call)

                    except Exception as e:
                        logger.error(f"[web:{self.session_id}] receiver payload error: {e}")

                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[web:{self.session_id}] receiver loop error: {e}")
            if self.active:
                await self.send_event({"type": "error", "message": "The AI line dropped. Please call again."})
                self.active = False
        logger.info(f"[web:{self.session_id}] receiver loop ended")

    async def _handle_tool_calls(self, tool_call):
        function_responses = []
        for fc in tool_call.function_calls:
            fn_name = fc.name
            call_id = getattr(fc, "id", None)
            fn_args = dict(fc.args) if fc.args else {}
            self.transcript_log.append({"sender": "system", "text": f"Tool call: {fn_name}({fn_args})"})

            limit = 8 if fn_name in ("save_lead", "send_details_email") else 3
            if fn_name == "send_details_email":
                raw_email = str(fn_args.get("to_email", "")).strip().lower()
                cleaned_email = (
                    raw_email.replace(" at the rate ", "@")
                    .replace(" at ", "@")
                    .replace(" dot ", ".")
                    .replace(" ", "")
                    .rstrip(".")
                )
                fn_args["to_email"] = cleaned_email

            to_email = fn_args.get("to_email", "").strip().lower() if fn_name == "send_details_email" else None
            is_new_email = bool(to_email and (to_email not in self.sent_emails))

            self.tool_call_counts[fn_name] = self.tool_call_counts.get(fn_name, 0) + 1
            if self.tool_call_counts[fn_name] > limit and not is_new_email:
                result = f"Tool '{fn_name}' call limit reached. Tell the caller the team will follow up manually."
                function_responses.append(types.FunctionResponse(id=call_id, name=fn_name, response={"result": result}))
                continue

            if to_email:
                self.sent_emails.add(to_email)

            await self.send_event({
                "type": "tool",
                "name": fn_name,
                "status": "start",
                "email": to_email,
            })

            if fn_name == "save_lead":
                self.lead_saved = True
                args = {
                    "name": fn_args.get("name", ""),
                    "email": fn_args.get("email", ""),
                    "phone": fn_args.get("phone", ""),
                    "company": fn_args.get("company", ""),
                    "requirement": fn_args.get("requirement", ""),
                    "interest_level": fn_args.get("interest_level", "warm"),
                    "language": fn_args.get("language", "hindi"),
                    "session_id": self.session_id,
                }
                asyncio.create_task(self._run_tool_bg(save_website_lead, args, fn_name))
                result = "Lead saved successfully."
            elif fn_name == "send_details_email":
                args = {
                    "to_email": fn_args.get("to_email", ""),
                    "name": fn_args.get("name", ""),
                    "personal_note": fn_args.get("personal_note", ""),
                    "requirement": fn_args.get("requirement", ""),
                }
                asyncio.create_task(self._run_tool_bg(send_website_email, args, fn_name))
                result = f"Email is being sent to {fn_args.get('to_email')}."
            else:
                result = f"Unknown tool: {fn_name}"

            self.transcript_log.append({"sender": "system", "text": f"Tool result: {result}"})
            function_responses.append(types.FunctionResponse(id=call_id, name=fn_name, response={"result": result}))

        try:
            if hasattr(self.session, "send_tool_response"):
                await self.session.send_tool_response(function_responses=function_responses)
            else:
                await self.session.send(
                    input=types.LiveClientToolResponse(function_responses=function_responses)
                )
        except Exception as e:
            logger.error(f"[web:{self.session_id}] error sending tool response: {e}")

    async def _run_tool_bg(self, handler, args: dict, fn_name: str):
        try:
            res = await asyncio.to_thread(handler, **args)
            logger.info(f"[web:{self.session_id}] background tool {fn_name} done: {res}")
            await self.send_event({
                "type": "tool",
                "name": fn_name,
                "status": "done",
                "email": args.get("to_email") if fn_name == "send_details_email" else None,
            })
        except Exception as e:
            logger.error(f"[web:{self.session_id}] background tool {fn_name} failed: {e}")
            await self.send_event({"type": "tool", "name": fn_name, "status": "error"})
            # The tool already reported instant success to keep latency low, so
            # tell the model the truth and let it correct itself mid-call.
            if fn_name == "send_details_email" and self.active and self.session:
                try:
                    await self.session.send(
                        input=types.LiveClientContent(
                            turns=[types.Content(role="user", parts=[types.Part.from_text(text=(
                                "SYSTEM NOTE (not the caller speaking): the email you tried to send "
                                "actually FAILED to deliver. Briefly apologize to the caller and assure "
                                "them the DeployMate team will email the details manually within a few hours."
                            ))])],
                            turn_complete=True,
                        )
                    )
                except Exception:
                    pass

    async def close(self):
        if not self.active and self.session is None:
            return
        logger.info(f"[web:{self.session_id}] closing web pipeline")
        self.active = False
        if self.stt_task:
            self.stt_task.cancel()
            try:
                await self.stt_task
            except asyncio.CancelledError:
                pass
        if self.receiver_task:
            self.receiver_task.cancel()
            try:
                await self.receiver_task
            except asyncio.CancelledError:
                pass
        if self.exit_stack:
            try:
                await self.exit_stack.aclose()
            except Exception as e:
                logger.error(f"[web:{self.session_id}] error closing exit stack: {e}")

        # Persist the conversation on the lead doc (creates one if the agent
        # never called save_lead, so no website call is ever lost).
        await self._flush_user_text()
        await self._flush_agent_text()

        # Guarantee 100% English Latin script in transcript log before database storage
        clean_log = []
        for entry in self.transcript_log:
            c_entry = dict(entry)
            if "text" in c_entry and isinstance(c_entry["text"], str):
                c_entry["text"] = devanagari_to_english(c_entry["text"]).strip()
            clean_log.append(c_entry)
        self.transcript_log = clean_log

        transcript = [t for t in self.transcript_log if t.get("sender") in ("user", "assistant")]
        duration = int(time.monotonic() - self.started_at)
        if transcript:
            try:
                await asyncio.to_thread(
                    attach_transcript_to_lead, self.session_id, self.transcript_log, duration
                )
            except Exception as e:
                logger.error(f"[web:{self.session_id}] failed to persist transcript: {e}")
