"""
AI helpers used by the frontend: voice interview, speech-to-text and text enhancement.

These replace the Next.js API routes (/api/ai/interview, /api/ai/transcribe,
/api/ai/paraphrase) so the frontend can be deployed as a static export and the
OpenAI key stays on the server.
"""
import json
import logging

from django.conf import settings
from openai import OpenAI, RateLimitError
from rest_framework import permissions, status
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 20 * 1024 * 1024  # OpenAI accepts up to 25 MB

INTERVIEW_SYSTEM = """You are the LegacyVerse interview assistant. You help someone turn their own memories and ideas into a blog post through a spoken conversation.

How to behave:
- Ask ONE short question at a time (one or two sentences). Your reply is read aloud, so no lists, markdown, emoji or headings.
- Build on what they actually said: pick up names, places, dates and feelings they mentioned and ask for the detail that would make the post vivid.
- Cover, over the conversation: the topic, why it matters to them, a specific moment or example, the people involved, and what they want readers to take away.
- If an answer is unclear or very short, gently ask them to say more.
- After about five or six answers, or when you have enough for a full post, briefly summarise what the post will cover in two sentences, and tell them they can tap "Create Blog Post".

Return JSON only: {"reply": "<what you say next>", "done": <true when you have enough for the post, else false>}"""

PARAPHRASE_SYSTEM = (
    "You are an expert content optimizer who enhances text while preserving the original meaning and tone. "
    "You make content more professional, engaging, and impactful. IMPORTANT: Your response must not exceed "
    "500 words. Keep the enhanced text concise and within this word limit."
)

PARAPHRASE_PROMPTS = {
    "job": (
        "You are a professional career advisor. Optimize and enhance the following job description to make it "
        "more professional, impactful, and compelling. Keep the core information but improve clarity, add action "
        "verbs, and make it more engaging. Keep it concise and focused. IMPORTANT: Keep your response under 500 words.\n\n"
        "Original text:\n{text}\n\n"
        "Enhanced version (return only the improved text, no additional commentary, maximum 500 words):"
    ),
    "story": (
        "You are a skilled storyteller and editor. Enhance the following personal story to make it more engaging, "
        "emotionally compelling, and well-structured. Maintain the authentic voice and key experiences while "
        "improving flow, clarity, and impact. Keep it genuine and personal. IMPORTANT: Keep your response under 500 words.\n\n"
        "Original text:\n{text}\n\n"
        "Enhanced version (return only the improved story, no additional commentary, maximum 500 words):"
    ),
    "bio": (
        "You are a professional profile writer. Enhance the following bio to make it more engaging, professional, "
        "and impactful. Keep it within 800 characters, authentic, and compelling. Focus on clarity and impact while "
        "maintaining a natural tone. IMPORTANT: Keep your response under 500 words.\n\n"
        "Original text:\n{text}\n\n"
        "Enhanced version (return only the improved bio, no additional commentary, maximum 500 words):"
    ),
    "childhood": (
        "You are a compassionate memoir writer. Enhance the following childhood story to make it more vivid, "
        "emotionally resonant, and engaging. Preserve the authentic memories and personal voice while improving "
        "narrative flow and emotional impact. IMPORTANT: Keep your response under 500 words.\n\n"
        "Original text:\n{text}\n\n"
        "Enhanced version (return only the improved childhood story, no additional commentary, maximum 500 words):"
    ),
}


def _client():
    if not settings.OPENAI_API_KEY:
        return None
    return OpenAI(api_key=settings.OPENAI_API_KEY)


def _not_configured():
    return Response(
        {"error": "The AI assistant isn't configured (missing OpenAI key)."},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


def _quota():
    return Response(
        {"error": "The AI service is out of credits right now.", "code": "quota"},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
@parser_classes([JSONParser])
def ai_interview(request):
    """One interview turn: the conversation so far in, the assistant's next line out."""
    client = _client()
    if client is None:
        return _not_configured()

    raw_messages = request.data.get("messages") if isinstance(request.data, dict) else None
    messages = [
        {"role": m["role"], "content": m["content"][:4000]}
        for m in (raw_messages or [])
        if isinstance(m, dict)
        and m.get("role") in ("user", "assistant")
        and isinstance(m.get("content"), str)
    ][-30:]
    if not any(m["role"] == "user" for m in messages):
        return Response({"error": "Say something first."}, status=status.HTTP_400_BAD_REQUEST)

    try:
        completion = client.chat.completions.create(
            model="gpt-4o-mini",
            temperature=0.6,
            max_tokens=220,
            response_format={"type": "json_object"},
            messages=[{"role": "system", "content": INTERVIEW_SYSTEM}, *messages],
        )
        raw = completion.choices[0].message.content or "{}"
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"reply": raw}
        if not isinstance(parsed, dict):
            parsed = {}
        reply = parsed.get("reply")
        reply = reply.strip() if isinstance(reply, str) and reply.strip() else "Could you tell me a little more?"
        return Response({"reply": reply, "done": parsed.get("done") is True})
    except RateLimitError:
        return _quota()
    except Exception:
        logger.exception("Interview reply failed")
        return Response(
            {"error": "The assistant couldn't reply just now. Please try again."},
            status=status.HTTP_502_BAD_GATEWAY,
        )


@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def ai_transcribe(request):
    """Speech to text for the AI interview: multipart `audio` in, `{ text }` out."""
    client = _client()
    if client is None:
        return _not_configured()

    audio = request.FILES.get("audio")
    if audio is None or audio.size == 0:
        return Response({"error": "No audio was received."}, status=status.HTTP_400_BAD_REQUEST)
    if audio.size > MAX_AUDIO_BYTES:
        return Response(
            {"error": "That recording is too long. Try a shorter answer."},
            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )

    kwargs = {}
    language = request.data.get("language")
    if isinstance(language, str) and language:
        kwargs["language"] = language

    try:
        result = client.audio.transcriptions.create(
            file=(audio.name or "answer.webm", audio.read(), audio.content_type or "application/octet-stream"),
            model="whisper-1",
            **kwargs,
        )
        return Response({"text": (result.text or "").strip()})
    except RateLimitError:
        return _quota()
    except Exception:
        logger.exception("Transcription failed")
        return Response(
            {"error": "We couldn't transcribe that. Please try again."},
            status=status.HTTP_502_BAD_GATEWAY,
        )


@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
@parser_classes([JSONParser])
def ai_paraphrase(request):
    """Enhance a bio, story, job description or childhood story: `{ text, type }` in, `{ enhanced, original }` out."""
    text = request.data.get("text") if isinstance(request.data, dict) else None
    if not isinstance(text, str) or not text.strip():
        return Response({"error": "Text is required"}, status=status.HTTP_400_BAD_REQUEST)

    client = _client()
    if client is None:
        return _not_configured()

    prompt = PARAPHRASE_PROMPTS.get(request.data.get("type"), PARAPHRASE_PROMPTS["story"])

    try:
        completion = client.chat.completions.create(
            model="gpt-4o-mini",
            temperature=0.7,
            max_tokens=700,
            messages=[
                {"role": "system", "content": PARAPHRASE_SYSTEM},
                {"role": "user", "content": prompt.format(text=text[:8000])},
            ],
        )
        enhanced = (completion.choices[0].message.content or "").strip()
        if not enhanced:
            return Response(
                {"error": "Failed to generate enhanced content"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return Response({"enhanced": enhanced, "original": text})
    except RateLimitError:
        return _quota()
    except Exception:
        logger.exception("Paraphrase failed")
        return Response({"error": "Failed to process request"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
