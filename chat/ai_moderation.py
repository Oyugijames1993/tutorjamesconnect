import json
import logging

from django.conf import settings
from openai import OpenAI, OpenAIError

logger = logging.getLogger(__name__)

PROFESSIONAL = "professional"
SLIGHTLY_UNPROFESSIONAL = "slightly_unprofessional"
ABUSIVE = "abusive"


def assess_professionalism(message):
    """
    Assess an outgoing provider/admin message.

    Returns:
        {
            "classification": str,
            "reason": str,
            "suggested_text": str
        }

    Raises an exception when the AI service is unavailable.
    The caller decides how to handle assessment failures.
    """

    if not isinstance(message, str) or not message.strip():
        raise ValueError("A non-empty message is required.")

    if len(message) > 4000:
        raise ValueError("Message exceeds the 4,000-character limit.")

    if not settings.OPENAI_API_KEY:
        raise RuntimeError("OpenAI API key is not configured.")

    client = OpenAI(api_key=settings.OPENAI_API_KEY)

    response = client.chat.completions.create(
        model=settings.OPENAI_MODEL,
        messages=[
            {
                "role": "system",
                "content": """
You assess professionalism in business conversations on a service
marketplace.

Assess the tone of the supplied message, not whether you agree with
its content.

Return a JSON object with exactly these fields:
{
  "classification": "professional",
  "reason": "",
  "suggested_text": ""
}

Allowed classifications:

1. professional
Clear, respectful and appropriate business communication.
Firm disagreement, complaints, direct instructions, boundaries,
and reasonable negotiation are professional when expressed
respectfully.

2. slightly_unprofessional
Mild rudeness, unnecessary harshness, dismissiveness, sarcasm,
impatience, or disrespect that does not amount to serious abuse.

3. abusive
Threats, intimidation, severe personal insults, targeted harassment,
degrading abuse, or hateful slurs.

Important safeguards:
- Do not mistake direct language for disrespect.
- Do not penalize dialect, informal but harmless language, or
  ordinary frustration.
- Do not classify a firm refusal or disagreement as abusive.
- Consider the actual wording and context available in the message.
- Do not invent context or assume malicious intent.

For professional messages:
- reason must be an empty string.
- suggested_text must be an empty string.

For slightly_unprofessional messages:
- Give a brief, neutral reason.
- Suggest a more professional version.
- Preserve the original meaning, facts, concerns, boundaries,
  requests and negotiating position.
- Do not invent promises or make the sender unnecessarily apologetic.

For abusive messages:
- Give a brief, neutral reason.
- suggested_text must be an empty string.

Return valid JSON only. Do not include Markdown fences.
"""
            },
            {
                "role": "user",
                "content": message
            }
        ],
        response_format={"type": "json_object"},
        temperature=0,
        max_tokens=500,
        timeout=20,
    )

    content = response.choices[0].message.content

    if not content:
        raise ValueError("AI returned an empty assessment.")

    result = json.loads(content)

    classification = result.get("classification")
    if classification not in (
        PROFESSIONAL,
        SLIGHTLY_UNPROFESSIONAL,
        ABUSIVE,
    ):
        raise ValueError("AI returned an invalid classification.")

    reason = result.get("reason", "")
    suggested_text = result.get("suggested_text", "")

    if not isinstance(reason, str) or not isinstance(suggested_text, str):
        raise ValueError("AI returned invalid assessment fields.")

    if classification == SLIGHTLY_UNPROFESSIONAL and not suggested_text.strip():
        raise ValueError("AI did not provide a revision suggestion.")

    if classification != SLIGHTLY_UNPROFESSIONAL:
        suggested_text = ""

    return {
        "classification": classification,
        "reason": reason[:300],
        "suggested_text": suggested_text[:4000],
    }
