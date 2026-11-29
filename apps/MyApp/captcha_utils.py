"""
Self-Hosted Cryptographic CAPTCHA Engine (Zero Third-Party Dependencies).

Designed specifically for multi-worker Gunicorn + PostgreSQL DatabaseCache and
local SQLite deployments without writing anonymous rows to django_session:
  - Visual arithmetic puzzle rendered to noisy/distorted PNG via Pillow.
  - Answer hash (HMAC-SHA256 bound to SECRET_KEY + scope + single-use nonce)
    is signed with Django's TimestampSigner; the plaintext answer never leaves
    the server.
  - Atomic single-use nonce consumption via cache.add(...) burns a token on the
    very first verification attempt (blocking replay & brute-force guesses).
  - Scope binding prevents tokens minted for one endpoint (e.g. inquiry) from
    being replayed against another endpoint (e.g. owner login or developer OTP).
"""

import base64
import hashlib
import hmac
import io
import logging
import re
import secrets
from typing import Dict, Tuple

from django.conf import settings
from django.core.cache import cache
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger('MyApp.captcha')

CAPTCHA_SIGNER_SALT = 'sutawane.captcha.v1'
CAPTCHA_TTL_SECONDS = 900  # 15 minutes
VALID_CAPTCHA_SCOPES = frozenset({'public_inquiry', 'login_owner', 'dev_otp'})

_RNG = secrets.SystemRandom()
_INT_PATTERN = re.compile(r'^[+-]?\d{1,4}$')


def _get_signer() -> TimestampSigner:
    return TimestampSigner(salt=CAPTCHA_SIGNER_SALT)


def _compute_answer_hash(scope: str, nonce: str, answer_str: str) -> str:
    msg = f"{scope}:{nonce}:{answer_str}".encode('utf-8')
    key = str(settings.SECRET_KEY).encode('utf-8')
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def _load_captcha_font(size: int = 24):
    """Loads FreeType default font cleanly across Linux/Docker and Windows."""
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _render_math_captcha_png(expression: str) -> bytes:
    """
    Renders a clean-yet-obfuscated arithmetic CAPTCHA PNG image in memory.
    Uses per-character random rotation, jittered vertical placement, and
    curved + straight interference strokes to deter automated OCR bots while
    remaining effortless for human visitors to read.
    """
    width, height = 188, 54
    img = Image.new('RGB', (width, height), (244, 247, 255))
    draw = ImageDraw.Draw(img)

    # Subtle vertical-ish background tint bands
    for x in range(0, width, 6):
        tint_shift = _RNG.randint(-6, 6)
        r = max(230, min(252, 241 + tint_shift))
        g = max(235, min(253, 245 + tint_shift))
        b = max(242, min(255, 254 + tint_shift))
        draw.line([(x, 0), (x, height)], fill=(r, g, b), width=6)

    # Light background interference arcs and diagonal strokes
    line_palette = [
        (199, 210, 254),
        (186, 230, 253),
        (203, 213, 225),
        (221, 214, 254),
    ]
    for _ in range(5):
        color = _RNG.choice(line_palette)
        x1, y1 = _RNG.randint(0, width // 2), _RNG.randint(0, height)
        x2, y2 = _RNG.randint(width // 2, width), _RNG.randint(0, height)
        draw.line([(x1, y1), (x2, y2)], fill=color, width=_RNG.randint(1, 2))

    for _ in range(2):
        color = _RNG.choice(line_palette)
        ax1 = _RNG.randint(-20, 40)
        ay1 = _RNG.randint(0, height // 2)
        ax2 = _RNG.randint(width - 40, width + 20)
        ay2 = _RNG.randint(height // 2, height + 20)
        draw.arc([(ax1, ay1), (ax2, ay2)], start=_RNG.randint(0, 120), end=_RNG.randint(180, 320), fill=color, width=1)

    font = _load_captcha_font(size=24)
    ink_palette = [
        (15, 23, 42),
        (30, 58, 138),
        (67, 56, 202),
        (17, 24, 39),
    ]

    # Render each non-space character slightly rotated & vertically jittered
    tokens = [ch for ch in expression if ch != ' ']
    slot_width = (width - 24) / max(len(tokens), 1)
    cursor_x = 14.0

    for ch in tokens:
        char_canvas = Image.new('RGBA', (34, 42), (0, 0, 0, 0))
        char_draw = ImageDraw.Draw(char_canvas)
        ink = _RNG.choice(ink_palette)
        char_draw.text((8, 6), ch, font=font, fill=ink + (255,))
        angle = _RNG.randint(-12, 12) if ch not in ('+', '-', '=', '?') else _RNG.randint(-6, 6)
        rotated = char_canvas.rotate(angle, resample=Image.Resampling.BICUBIC, expand=False)
        pos_x = int(cursor_x + _RNG.randint(-2, 2))
        pos_y = 6 + _RNG.randint(-4, 5)
        img.paste(rotated, (pos_x, pos_y), rotated)
        cursor_x += slot_width

    # Foreground thin noise lines & subtle dots
    for _ in range(3):
        color = _RNG.choice([(148, 163, 184), (165, 180, 252)])
        draw.line(
            [(_RNG.randint(4, width - 4), _RNG.randint(4, height - 4)),
             (_RNG.randint(4, width - 4), _RNG.randint(4, height - 4))],
            fill=color,
            width=1,
        )

    for _ in range(55):
        dot_color = _RNG.choice([(148, 163, 184), (129, 140, 248), (100, 116, 139)])
        dx, dy = _RNG.randint(2, width - 3), _RNG.randint(2, height - 3)
        draw.point((dx, dy), fill=dot_color)

    buf = io.BytesIO()
    img.save(buf, format='PNG', optimize=True)
    return buf.getvalue()


def generate_captcha_challenge(scope: str) -> Dict[str, str]:
    """
    Creates a new cryptographic visual math CAPTCHA challenge for the given scope.
    Does NOT mutate request.session, making public page GETs stateless and safe.
    """
    clean_scope = (scope or '').strip()
    if clean_scope not in VALID_CAPTCHA_SCOPES:
        raise ValueError(f"Unsupported CAPTCHA scope: {clean_scope}")

    if _RNG.randint(0, 1) == 0:
        left = _RNG.randint(11, 49)
        right = _RNG.randint(2, 19)
        answer = left + right
        expression = f"{left} + {right} = ?"
    else:
        left = _RNG.randint(16, 59)
        right = _RNG.randint(2, min(19, left - 3))
        answer = left - right
        expression = f"{left} - {right} = ?"

    nonce = secrets.token_urlsafe(12)
    answer_hash = _compute_answer_hash(clean_scope, nonce, str(answer))
    token = _get_signer().sign_object({
        'n': nonce,
        's': clean_scope,
        'h': answer_hash,
    })

    png_bytes = _render_math_captcha_png(expression)
    image_data_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode('ascii')

    return {
        'token': token,
        'image_data_url': image_data_url,
        'scope': clean_scope,
        'expires_in': CAPTCHA_TTL_SECONDS,
    }


def verify_captcha_submission(
    token: str,
    answer: str,
    expected_scope: str,
    honeypot_value: str = '',
    max_age: int = CAPTCHA_TTL_SECONDS,
) -> Tuple[bool, str]:
    """
    Validates a submitted CAPTCHA challenge and optional honeypot trap.
    Burns the single-use nonce on the first attempt so neither correct nor
    incorrect tokens can ever be replayed or brute-forced.
    """
    if honeypot_value and str(honeypot_value).strip():
        return False, "Automated submission blocked. Please try again manually."

    clean_token = (token or '').strip()
    raw_answer = str(answer if answer is not None else '').strip()
    if not clean_token or not raw_answer:
        return False, "Please solve the math security check before submitting."

    if expected_scope not in VALID_CAPTCHA_SCOPES:
        return False, "Invalid security verification scope."

    try:
        payload = _get_signer().unsign_object(clean_token, max_age=max_age)
    except SignatureExpired:
        return False, "Security check expired. Please solve the refreshed math puzzle."
    except BadSignature:
        return False, "Invalid security verification token. Please refresh the puzzle and try again."

    if not isinstance(payload, dict):
        return False, "Malformed security verification token. Please refresh and try again."

    nonce = str(payload.get('n') or '').strip()
    token_scope = str(payload.get('s') or '').strip()
    expected_hash = str(payload.get('h') or '').strip()

    if not nonce or not expected_hash or token_scope != expected_scope:
        return False, "Security check mismatch. Please refresh the puzzle and try again."

    # Single-use atomic nonce burn BEFORE checking the answer prevents brute-force
    used_key = f"captcha_used:{token_scope}:{nonce}"
    try:
        was_unused = cache.add(used_key, 1, timeout=max_age + 60)
    except Exception as exc:
        logger.warning("CAPTCHA replay cache unavailable for scope '%s': %s", token_scope, exc)
        was_unused = True

    if not was_unused:
        return False, "Security check already used or expired. Please solve the new puzzle shown."

    if not _INT_PATTERN.match(raw_answer):
        return False, "Please enter the numeric answer to the security puzzle."

    normalized_answer = str(int(raw_answer))
    candidate_hash = _compute_answer_hash(token_scope, nonce, normalized_answer)
    if not hmac.compare_digest(expected_hash, candidate_hash):
        return False, "Incorrect security answer. Please solve the new puzzle shown."

    return True, ""
