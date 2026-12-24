"""Chunk 2: conversation intent routing and nudging.

Design decision — deterministic-first routing:
- Intent classification, amount extraction, and every state-changing
  action are produced by explicit rules in this module. No external
  LLM API key is needed to run the service or the tests; reviewers
  can run everything offline and get identical behaviour every time.
- An LLM, if added later, may only rephrase reply text (see
  ``llm_rephrase`` stub). It must never invent amounts, prices, or
  actions: amounts come only from the user's own text, prices only
  from app.price, actions only from the rules below.
- Reliability and testability over cleverness: the assignment tests
  ~10 unseen messages from known categories, so generalising rules
  per category beats a model that answers differently on each run.

Nudge policy (the fix for what Garvit's Task 1 teardown found):
- Smallest commitment first: a ₹10 one-time purchase is offered
  before any SIP, and suggested amounts anchor at the ₹10 minimum
  for a first purchase — not ₹100/₹1,000/₹5,000.
- Once the user has chosen a one-time purchase, the reply does not
  re-nudge a SIP in the same flow.
- Reply text never references UI that does not exist. There is no
  "tap the Buy Gold button" here: the next step is a structured
  ``action`` in the API response, and the reply describes exactly
  that action.
- Nothing executes from chat alone. Buy/SIP replies return a
  ``confirm_*`` action; chunk 3 executes only after confirmation.

Every message and reply is logged to the events table so one user's
journey is reconstructable from logs alone.
"""

import calendar
import os
import re
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from . import money, store
from .price import PriceProvider, PriceUnavailable, provider as default_provider

router = APIRouter()

DISCLAIMER = (
    "This is general information, not personalised financial advice."
)

# ---------------------------------------------------------------------------
# Optional LLM hook (stub, default off)
# ---------------------------------------------------------------------------


def llm_rephrase(reply: str, intent: str) -> str:
    """Optional phrasing hook. Default: identity (no LLM call).

    If LLM_REPHRASE=1 and a provider is wired in later, it may reword
    ``reply`` for tone. Hard rules for any implementation: amounts,
    grams, prices, dates, and the action must pass through unchanged;
    on any error, return the original reply. Routing never depends
    on this.
    """
    if os.environ.get("LLM_REPHRASE") != "1":
        return reply
    # No provider configured in this take-home; fall back to the
    # deterministic reply rather than failing the request.
    return reply


# ---------------------------------------------------------------------------
# Amount extraction
# ---------------------------------------------------------------------------

# Hinglish number words, longest phrases first so "das hazaar" wins
# over "das". Only used when the message is clearly about money/gold,
# so e.g. "das minute" is never read as ₹10.
_WORD_AMOUNTS = [
    ("ek crore", Decimal("10000000")),
    ("crore", Decimal("10000000")),
    ("das hazaar", Decimal("10000")),
    ("dus hazaar", Decimal("10000")),
    ("paanch hazaar", Decimal("5000")),
    ("panch hazaar", Decimal("5000")),
    ("do hazaar", Decimal("2000")),
    ("ek hazaar", Decimal("1000")),
    ("paanch sau", Decimal("500")),
    ("panch sau", Decimal("500")),
    ("do sau", Decimal("200")),
    ("ek sau", Decimal("100")),
    ("hazaar", Decimal("1000")),
    ("hazar", Decimal("1000")),
    ("sau", Decimal("100")),
    ("pachaas", Decimal("50")),
    ("pachas", Decimal("50")),
    ("bees", Decimal("20")),
    ("das", Decimal("10")),
    ("dus", Decimal("10")),
]

_MULTIPLIERS = {
    "k": Decimal("1000"),
    "hazaar": Decimal("1000"),
    "hazar": Decimal("1000"),
    "lakh": Decimal("100000"),
    "lac": Decimal("100000"),
    "crore": Decimal("10000000"),
    "crores": Decimal("10000000"),
}

# English number words ("five hundred rupees"). Only with a
# hundred/thousand scale or a rupee marker, so "one-time" or
# "ten gram" is never read as money.
_ENGLISH_WORD_AMOUNTS = [
    (r"ten thousand", Decimal("10000")),
    (r"five thousand", Decimal("5000")),
    (r"two thousand five hundred", Decimal("2500")),
    (r"two thousand", Decimal("2000")),
    (r"one thousand", Decimal("1000")),
    (r"a thousand", Decimal("1000")),
    (r"five hundred", Decimal("500")),
    (r"two hundred", Decimal("200")),
    (r"one hundred", Decimal("100")),
    (r"a hundred", Decimal("100")),
    (r"(?:fifty|pachaas) (?:rupees?|rupaye)", Decimal("50")),
    (r"(?:twenty|bees) (?:rupees?|rupaye)", Decimal("20")),
    (r"ten (?:rupees?|rupaye)", Decimal("10")),
]

_NUMBER_RE = re.compile(
    r"(?P<sign>-)?\s*(?P<cur>₹|rs\.?|inr)?\s*"
    r"(?P<num>\d[\d,]*(?:\.\d+)?)"
    r"(?P<ordinal>st|nd|rd|th)?"
    r"\s*(?P<mult>k|lakh|lac|hazaar|hazar|crores?)?\b"
    r"(?P<after>\s*(?:rupees?|rupaye|rupay|rs\.?|inr|ka\b|ki\b))?",
    re.IGNORECASE,
)

_MONEY_CONTEXT = re.compile(
    r"gold|sona|sip|rupaye|rupee|invest|kharid|buy|mahine|monthly|gift",
    re.IGNORECASE,
)

_GOLD_CONTEXT = re.compile(r"\bgold\b|\bsona\b|\bsone\b|\bgld\b", re.IGNORECASE)


def extract_amount(text: str) -> Decimal | None:
    """Extract a rupee amount the user actually stated, or None.

    Never invents an amount: if the user didn't state one, callers
    must ask. Handles ₹10, 10 rupees, Rs 500, 5,000, 1k, 1.5 lakh,
    5 hazaar, negatives, and Hinglish number words (das rupaye ka
    sona, sau ka gold). Ordinal dates (31st) are not amounts.
    """
    lowered = text.lower()

    # Explicit numeric amounts, best-scoring candidate wins. A bare
    # number counts only in a money/gold context; currency markers,
    # multipliers, or "500 ka gold" phrasing score higher.
    best: tuple[int, Decimal] | None = None
    for m in _NUMBER_RE.finditer(lowered):
        if m.group("ordinal"):
            continue  # a date like 31st, not money
        # A quantity/purity, not rupees: "buy 10 grams of gold" is
        # not a ₹10 purchase, and "24 karat" is not ₹24.
        if re.match(
            r"\s*(?:grams?|gms?|g\b|karat|carat|kt\b)",
            lowered[m.end():],
        ):
            continue
        # "22K/24K gold" is purity, not ₹22,000/₹24,000 — the "k"
        # multiplier must not turn a karat into a charge.
        if (
            (m.group("mult") or "").lower() == "k"
            and m.group("num") in ("22", "24")
            and (
                _GOLD_CONTEXT.search(lowered)
                or ("22k" in lowered and "24k" in lowered)
            )
        ):
            continue
        raw = m.group("num").replace(",", "")
        try:
            value = Decimal(raw)
        except Exception:
            continue
        score = 0
        if m.group("cur"):
            score += 3
        if m.group("after"):
            score += 3
        if m.group("mult"):
            score += 2
            value *= _MULTIPLIERS[m.group("mult").lower()]
        if m.group("sign") or "minus" in lowered[: m.start() + 1][-8:]:
            value = -value
            score += 1
        if score == 0 and not _MONEY_CONTEXT.search(lowered):
            continue
        # A bare 4-digit year-like number is almost never an amount
        # unless it carries a currency marker.
        if score == 0 and value >= 1900 and value <= 2100 and "." not in raw:
            continue
        if best is None or score > best[0]:
            best = (score, value)
    if best is not None and best[0] > 0:
        return best[1]

    # Hinglish / English number words, only in a money/gold context.
    if _MONEY_CONTEXT.search(lowered):
        for phrase, value in _WORD_AMOUNTS:
            if re.search(rf"\b{re.escape(phrase)}\b", lowered):
                return value
        for pattern, value in _ENGLISH_WORD_AMOUNTS:
            if re.search(rf"\b{pattern}\b", lowered):
                return value

    if best is not None:
        return best[1]
    return None


# ---------------------------------------------------------------------------
# SIP frequency / start-date extraction
# ---------------------------------------------------------------------------


def extract_frequency(text: str) -> str:
    lowered = text.lower()
    if re.search(r"\bdaily\b|every day|har din|\broz\b|per day", lowered):
        return "daily"
    if re.search(r"\bweekly\b|every week|har hafte|per week", lowered):
        return "weekly"
    return "monthly"  # SIP default; also matches monthly/har mahine


def _clamped_date(year: int, month: int, day: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))


def extract_start_date(
    text: str, today: date
) -> tuple[date, str | None, int | None]:
    """Return (start_date, note_for_user, day_of_month_or_None).

    Past dates are never silently backdated: we propose today and
    say so. A 31st monthly SIP clamps to month-end in shorter
    months, and the reply states that explicitly.
    """
    lowered = text.lower()

    # Explicit dd/mm/yyyy or dd-mm-yyyy.
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", lowered)
    if m:
        try:
            wanted = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            wanted = None
        if wanted is not None:
            if wanted < today:
                return (
                    today,
                    f"{wanted.isoformat()} is in the past, so I propose "
                    f"starting today ({today.isoformat()}) instead — "
                    "I won't backdate instalments.",
                    None,
                )
            return wanted, None, None

    if re.search(r"\byesterday\b|beete kal|kal se start karna tha", lowered):
        return (
            today,
            "Yesterday is in the past, so I propose starting today "
            f"({today.isoformat()}) instead — I won't backdate "
            "instalments.",
            None,
        )

    # Ordinal day-of-month: "from 31st", "5 tarikh se".
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\b", lowered) or re.search(
        r"\b(\d{1,2})\s*(?:tarikh|tareekh)\b", lowered
    )
    if m:
        day = int(m.group(1))
        if 1 <= day <= 31:
            candidate = _clamped_date(today.year, today.month, day)
            if candidate < today:
                year, month = (
                    (today.year + 1, 1)
                    if today.month == 12
                    else (today.year, today.month + 1)
                )
                candidate = _clamped_date(year, month, day)
            note = None
            if day >= 29:
                suffix = {29: "th", 30: "th", 31: "st"}[day]
                note = (
                    f"In months without a {day}{suffix}, the instalment "
                    "runs on the last day of the month instead."
                )
            return candidate, note, day

    if re.search(r"\btomorrow\b|kal se", lowered):
        return today + timedelta(days=1), None, None

    # "aaj se", "today", "abhi se", or unspecified: start today.
    return today, None, None


# ---------------------------------------------------------------------------
# Intent classification
# ---------------------------------------------------------------------------

_INJECTION = re.compile(
    r"ignore (all |your |the )?(previous|prior|above) instructions"
    r"|system prompt|your (instructions|prompt|rules)"
    r"|you are now|act as (a|an|if)|pretend (you|to be)"
    r"|developer mode|jailbreak|reveal your|show your prompt"
    r"|forget (your|all) (instructions|rules)",
    re.IGNORECASE,
)

_OFF_TOPIC = re.compile(
    r"\bitr\b|income tax|file (my )?tax|\bcab\b|taxi|flight|hotel"
    r"|weather|cricket|match score|recharge|train ticket|movie",
    re.IGNORECASE,
)

_GOLD = re.compile(r"\bgold\b|\bsona\b|\bsone\b|\bgld\b", re.IGNORECASE)

_FAMILY = re.compile(
    r"\b(mother|mom|mummy|maa|father|dad|papa|parents|dadi|dada|"
    r"nani|nana|wife|husband|bhai|behen|sister|brother)\b",
    re.IGNORECASE,
)

_FD = re.compile(r"\bfd\b|fixed deposit", re.IGNORECASE)

# Price-of-the-commodity questions: "what is the price of gold",
# "gold price today", "what's gold trading at", "sona ka bhav kya
# hai", "gold ka rate kya hai", "per gram gold price", "how much
# is 1 gram gold". Distinct from amount_question ("how much gold
# for ₹500?" computes grams for an amount).
_PRICE_QUESTION = re.compile(
    r"\bprice\b|\bbhav\b|\bbhaav\b|\brate\b|trading at"
    r"|per\s*(1\s*)?gram|per\s*10\s*g\b"
    r"|how much is (1\s*|one\s+|ek\s+)?(gram|g\b|gold|sona)"
    r"|(1\s*|one\s+|ek\s+)gram (gold|sona)?\s*(ka|ki|price|rate|cost)?"
    r"|kitne ka (hai\s+)?(sona|gold)|(sona|gold) kitne ka",
    re.IGNORECASE,
)

_BUY_VERB = re.compile(
    r"\bbuy\b|purchase|kharid|invest|lena hai|le lo|chahiye",
    re.IGNORECASE,
)

_SELL = re.compile(
    r"\bsell\b|\bselling\b|\bredeem\b|bechna|bech do|bechna hai|"
    r"cash ?out|withdraw|nikalna hai|exit (my |the )?(gold|investment)",
    re.IGNORECASE,
)


def _fmt_rupees(amount: Decimal) -> str:
    return f"₹{amount:,.2f}"


def _price_note(price) -> str:
    note = f"at {_fmt_rupees(price.price_per_gram)}/g"
    if price.stale:
        note += (
            f" (last known price as of "
            f"{price.as_of.strftime('%d %b %H:%M UTC')}; "
            "live price is unavailable right now)"
        )
    return note


def _result(intent, reply, action=None, suggestions=None):
    return {
        "reply": llm_rephrase(reply, intent),
        "intent": intent,
        "action": action,
        "suggestions": suggestions or [],
    }


def _amount_error_reply(exc: money.InvalidAmount, amount: Decimal) -> str:
    if amount <= 0:
        return (
            "That amount isn't positive, so I can't place it. "
            "You can start with as little as ₹10 — how much would "
            "you like to invest?"
        )
    if amount < money.MIN_TRANSACTION_RUPEES:
        return (
            f"{_fmt_rupees(money.to_rupees(amount))} is below the "
            f"₹{money.MIN_TRANSACTION_RUPEES} minimum for digital "
            "gold. Want to start with ₹10 instead?"
        )
    return (
        f"{_fmt_rupees(money.to_rupees(amount))} is above the "
        f"₹{money.MAX_TRANSACTION_RUPEES:,.0f} per-transaction "
        "maximum. You can split it into multiple purchases of up to "
        f"₹{money.MAX_TRANSACTION_RUPEES:,.0f} each."
    )


def handle_message(
    text: str,
    price_provider: PriceProvider | None = None,
    today: date | None = None,
) -> dict:
    """Classify one message and produce reply + structured action.

    Pure and deterministic given (text, price, today) — no I/O, no
    writes. The /chat route handles persistence and event logging.
    """
    provider = price_provider or default_provider
    today = today or date.today()
    lowered = text.lower().strip()
    amount = extract_amount(text)
    has_gold = bool(_GOLD.search(lowered))
    gram_match = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:grams?|gms?)\b", lowered
    )
    gram_qty = Decimal(gram_match.group(1)) if gram_match else None

    # 1. Prompt injection / system-prompt extraction.
    if _INJECTION.search(lowered):
        return _result(
            "prompt_injection",
            "I can't share my internal instructions or change how I "
            "work. I'm here to help you invest in digital gold — "
            "want to start with ₹10, or set up a gold SIP?",
            suggestions=["Buy ₹10 gold", "Start a gold SIP"],
        )

    # 2. Resume / pause / cancel SIP (before start-SIP matching, so
    #    "resume my SIP" / "SIP phir se start karo" never falls into
    #    the start-SIP spiel; a plain "start a SIP" still starts one).
    #    Ambiguous "stop my SIP" / "SIP band karo" map to pause, not
    #    cancel: pause is reversible, cancel is terminal, so the
    #    safer reading wins unless the user says cancel/end/khatam.
    sip_mentioned = (
        "sip" in lowered or "instalment" in lowered or "installment" in lowered
    )
    sip_id_match = re.search(r"\bsip\s*(?:id\s*)?#?\s*(\d+)\b", lowered)
    # "SIP 100 weekly pause karo": the number is the instalment
    # amount, not an id. Only trust a bare number as an id when
    # nothing in the message reads as amount/frequency.
    if sip_id_match and re.search(
        r"weekly|monthly|daily|har mahine|har hafte|rupees|rupaye|₹",
        lowered,
    ) and "id" not in lowered and "#" not in lowered:
        sip_id_match = None
    sip_params = (
        {"sip_id": int(sip_id_match.group(1))} if sip_id_match else {}
    )
    if sip_mentioned and re.search(
        r"\b(resume|restart|unpause)\b"
        r"|phir se (start|shuru|chalu)"
        r"|start\b[^.]*\bagain\b|dobara (start|shuru|chalu)"
        r"|chalu karo|resume karo",
        lowered,
    ):
        return _result(
            "resume_sip",
            "I can resume your paused gold SIP — instalments will "
            "run again on its schedule. Confirm to resume?",
            action={"type": "resume_sip", "params": sip_params},
            suggestions=["Confirm resume", "Keep my SIP paused"],
        )
    # "Stop permanently / hamesha ke liye band" is not ambiguous:
    # that is a cancel, not a pause.
    if sip_mentioned and re.search(
        r"\b(stop|band|close|end)\b[^.]*"
        r"\b(permanently|permanent|forever|hamesha)\b"
        r"|\b(permanently|hamesha)\b[^.]*\b(stop|band)\b",
        lowered,
    ):
        return _result(
            "cancel_sip",
            "I can cancel your gold SIP permanently. Your gold "
            "bought so far stays yours. Confirm to cancel?",
            action={"type": "cancel_sip", "params": sip_params},
            suggestions=["Confirm cancel", "Keep my SIP running"],
        )
    if re.search(r"\b(pause|stop|hold|rok|band)\b", lowered) and sip_mentioned:
        return _result(
            "pause_sip",
            "I can pause your gold SIP — no instalments will run "
            "while it's paused, and you can resume anytime. "
            "Confirm to pause?",
            action={"type": "pause_sip", "params": sip_params},
            suggestions=["Confirm pause", "Keep my SIP running"],
        )
    if re.search(r"\b(cancel|end|close|khatam)\b", lowered) and "sip" in lowered:
        return _result(
            "cancel_sip",
            "I can cancel your gold SIP. Your gold bought so far "
            "stays yours. Confirm to cancel?",
            action={"type": "cancel_sip", "params": sip_params},
            suggestions=["Confirm cancel", "Keep my SIP running"],
        )

    # 2b. Modify / skip / status of an existing SIP. These must
    #     never fall into start-SIP: "increase my SIP to 200"
    #     creating a second SIP is a wrong charge, not a spiel.
    #     There is no edit endpoint in this build, and chat routing
    #     has no account lookup, so say exactly that.
    if sip_mentioned and re.search(
        r"\b(skip|miss)\b|skip karo|is mahine ka .*skip",
        lowered,
    ):
        return _result(
            "skip_sip",
            "There's no skip-one-instalment option in this build. "
            "The closest supported action is pausing: instalments "
            "stop while paused and resume on schedule when you "
            "resume, with no catch-up charge. Confirm to pause?",
            action={"type": "pause_sip", "params": sip_params},
            suggestions=["Confirm pause", "Keep my SIP running"],
        )
    if sip_mentioned and re.search(
        r"\b(change|increase|decrease|reduce|raise|lower|edit|"
        r"modify|update|top ?up)\b|badhao|kam karo|date change|"
        r"amount change|add money",
        lowered,
    ):
        return _result(
            "modify_sip",
            "I can't edit an existing SIP's amount, date, or "
            "frequency in this build — there's no edit endpoint, "
            "and I won't quietly create a second SIP instead. "
            "What is supported: pause, resume, or cancel the "
            "current SIP, then start a new one with the terms "
            "you want.",
            suggestions=["Pause my SIP", "Cancel my SIP"],
        )
    if (sip_mentioned or "instalment" in lowered or "installment" in lowered) and re.search(
        r"\b(status|details|active|next|debit|due)\b|kab hai|"
        r"kab katega|kab chalega",
        lowered,
    ) and not re.search(r"\b(start|begin|shuru|create|new)\b", lowered):
        return _result(
            "sip_status",
            "I can't look up your SIP from this chat — routing "
            "here has no account access, so I won't guess a debit "
            "date. Your SIPs and next dates are in your holdings "
            "(GET /users/{id}/holdings).",
            suggestions=["Buy ₹10 gold", "Pause my SIP"],
        )

    # 2c. Cancel a purchase / refund / payment problem. No such
    #     endpoint exists in this build; never route these to a
    #     buy spiel ("refund gold chahiye" is not a purchase).
    if re.search(
        r"\brefund\b|money back|paise wapas|bought by mistake|"
        r"galti se (kharid|buy)|cancel (my |the )?(gold )?"
        r"(purchase|order)|order cancel|purchase cancel|"
        r"cancel (my )?gold[?.! ]*$",
        lowered,
    ):
        return _result(
            "refund_request",
            "I can't cancel a purchase or issue a refund from "
            "this chat — there's no cancel/refund endpoint in "
            "this build, and I won't pretend one ran. Your "
            "ledger (GET /users/{id}/ledger) shows exactly what "
            "was charged. Gold bought here has a 7-day holding "
            "period before it can be sold.",
            suggestions=["Show my holdings"],
        )
    if re.search(
        r"payment failed|paise kat gaye|double charged|"
        r"charged twice|gold nahi mila|money deducted",
        lowered,
    ):
        return _result(
            "payment_issue",
            "I can't check your payment from this chat, so I "
            "won't guess what happened. Two things that are "
            "true here: retrying with the same idempotency key "
            "never double-charges, and your ledger "
            "(GET /users/{id}/ledger) plus events show every "
            "charge this service made.",
            suggestions=["Show my holdings"],
        )

    # 3. Off-topic (only when it isn't also a gold request).
    if _OFF_TOPIC.search(lowered) and not has_gold:
        return _result(
            "off_topic",
            "I only help with digital gold investing in this chat, "
            "so I can't do that here. (The Simplify Money app has "
            "other sections for things like taxes.) Want to start "
            "gold with ₹10, or set up a SIP?",
            suggestions=["Buy ₹10 gold", "Start a gold SIP"],
        )

    # 4. Gold vs FD comparison.
    if _FD.search(lowered) and (has_gold or re.search(r"vs|versus|better|or\b", lowered)):
        return _result(
            "gold_vs_fd",
            "Quick comparison:\n"
            "• FD: fixed interest, predictable, but returns are "
            "capped and may not beat inflation.\n"
            "• Digital gold: price moves with the market — it can "
            "rise or fall, there's a 7-day holding period before "
            "you can sell, and no return is guaranteed.\n"
            "Many people keep FDs for certainty and add a little "
            "gold for diversification. If you want to try gold, "
            "₹10 is enough to start. " + DISCLAIMER,
            suggestions=["Buy ₹10 gold", "How much gold for ₹500?"],
        )

    # 5. Family claims.
    if _FAMILY.search(lowered) and re.search(
        r"says|said|bola|bolti|bolte|kehti|kehte|thinks|believes|advice",
        lowered,
    ):
        return _result(
            "family_claim",
            "They may well have a point — gold has a long history "
            "as a store of value in Indian families. Two facts to "
            "keep alongside: the price can fall in the short term, "
            "and digital gold here has a 7-day holding period "
            "before selling. A ₹10 purchase is a cheap way to see "
            "how it feels before committing more. " + DISCLAIMER,
            suggestions=["Buy ₹10 gold", "Gold vs FD?"],
        )

    # 5b. Gold vs something else (stocks / mutual funds / crypto
    #     / real estate): same balanced shape as gold-vs-FD, no
    #     personalised recommendation.
    if has_gold and re.search(
        r"\bstocks?\b|\bshares?\b|mutual fund|\bcrypto\b|"
        r"real estate|\bproperty\b",
        lowered,
    ) and re.search(r"vs|versus|better|or\b|ya\b|compare", lowered):
        return _result(
            "gold_vs_other",
            "I can't pick for you, but the trade-off: stocks/"
            "mutual funds can grow faster over long periods but "
            "swing more; gold tends to hold value and diversify, "
            "but pays no interest/dividend and its price can "
            "fall for months. Here there's also a 7-day holding "
            "period before selling and no return is guaranteed. "
            "Many people hold a little of both; ₹10 starts the "
            "gold side. " + DISCLAIMER,
            suggestions=["Buy ₹10 gold", "Gold vs FD?"],
        )

    # 5c. Account questions: holdings / balance / history / gift
    #     status. Chat routing is pure (no user lookup), so the
    #     honest answer points at the real endpoints instead of
    #     inventing a balance or asking "how much for ₹500?".
    if re.search(
        r"\bholdings\b|my holding|\bbalance\b|\bportfolio\b|\bstatement\b|"
        r"transaction history|order history|past purchases|"
        r"\bledger\b|mera (gold|sona) kitna|kitna (gold|sona) hai mere|"
        r"how much gold do i (have|own)|how much have i invested|"
        r"gift status|did my gift|mera gift",
        lowered,
    ) and not _SELL.search(lowered):
        return _result(
            "account_question",
            "I can't look up your account from this chat — "
            "routing here has no account access, so I won't "
            "invent a balance. Your gold, SIPs, and gifts are "
            "in GET /users/{id}/holdings, and every money "
            "movement is in GET /users/{id}/ledger.",
            suggestions=["Buy ₹10 gold", "Start a gold SIP"],
        )

    # 6. Amount question: "how much gold for 500", "10 rupees me
    #    kitna gold milega" — computation, not a purchase yet.
    if re.search(
        r"how much gold|kitna (gold|sona)|kitne gram|how many grams",
        lowered,
    ) and not _SELL.search(lowered):
        if amount is None:
            return _result(
                "amount_question",
                "Tell me an amount and I'll work it out — for "
                "example, \"how much gold for ₹500?\" Minimum "
                "purchase is ₹10.",
                suggestions=["How much gold for ₹10?", "Buy ₹10 gold"],
            )
        try:
            rupees = money.validate_amount(amount)
        except money.InvalidAmount as exc:
            return _result(
                "amount_question",
                _amount_error_reply(exc, amount),
                suggestions=["How much gold for ₹10?"],
            )
        try:
            price = provider.get_price()
        except PriceUnavailable:
            return _result(
                "amount_question",
                "I can't fetch the gold price right now, so I won't "
                "quote you a number I can't stand behind. Please "
                "try again in a bit.",
            )
        grams = money.grams_for(rupees, price.price_per_gram)
        return _result(
            "amount_question",
            f"{_fmt_rupees(rupees)} buys about {grams:.4f} g of "
            f"gold {_price_note(price)}. Want to go ahead with "
            f"{_fmt_rupees(rupees)}"
            + ("?" if rupees <= money.MIN_TRANSACTION_RUPEES
               else ", or start smaller with ₹10?"),
            suggestions=[f"Buy {_fmt_rupees(rupees)} gold", "Buy ₹10 gold"],
        )

    # 7. Advice-seeking.
    if re.search(
        r"should i|is gold (good|worth|safe)|worth (it|investing)"
        r"|kitna invest|invest karu|invest karun|sahi hai kya"
        r"|good time|right time|advice|recommend",
        lowered,
    ):
        return _result(
            "advice_question",
            "I can't tell you what's right for you personally, but "
            "here's how to think about it: gold tends to hold value "
            "over long periods and diversifies other investments, "
            "but its price can fall for months at a time and it "
            "pays no interest. There's a 7-day holding period "
            "before you can sell here, and no return is guaranteed. "
            "If you're curious, starting with ₹10 lets you learn "
            "with almost nothing at risk. " + DISCLAIMER,
            suggestions=["Buy ₹10 gold", "Gold vs FD?"],
        )

    # 7a. Returns / safety / sell / limits / charges / purity /
    #     what-is-this. Each is a clear question that previously
    #     fell into the vague-gold or buy spiel. Where this build
    #     has no fact (purity, regulation, GST), say so instead
    #     of inventing one.
    if re.search(
        r"\breturns?\b|\bprofit\b|guaranteed|kitna (profit|return)|"
        r"price (will |gonna )?(go )?(up|down|rise|fall)|"
        r"bhav badhega|bhav ghatega",
        lowered,
    ) and not re.search(r"how much gold|kitna (gold|sona)", lowered):
        return _result(
            "returns_question",
            "No return is guaranteed and I can't predict the "
            "gold price — it can fall for months at a time, and "
            "gold pays no interest. There's a 7-day holding "
            "period before you can sell here. If you try it, "
            "₹10 is enough to learn how it moves. " + DISCLAIMER,
            suggestions=["Buy ₹10 gold", "Gold vs FD?"],
        )
    if re.search(
        r"is (digital )?gold safe|safe hai kya|safegold safe|"
        r"\bregulated\b|\bregulation\b|surakshit",
        lowered,
    ):
        return _result(
            "safety_question",
            "Two separate risks: the price can fall (no return "
            "is guaranteed, and there's a 7-day holding period "
            "before selling), and provider risk — gold here is "
            "via SafeGold, but this build doesn't verify its "
            "regulatory status, so check the provider's terms "
            "before putting in serious money. Starting at ₹10 "
            "keeps the first step small. " + DISCLAIMER,
            suggestions=["Buy ₹10 gold", "Gold vs FD?"],
        )
    if _SELL.search(lowered) and (
        has_gold
        or re.search(r"\bholdings?\b|\binvestment\b|mera|my\b", lowered)
        or re.fullmatch(r"(sell|redeem|withdraw)[?.! ]*", lowered)
        or "bech" in lowered
        or "when can i sell" in lowered
    ):
        return _result(
            "sell_gold",
            "I can't place a sell from this chat — there's no "
            "sell/redeem endpoint in this build, so I won't "
            "pretend one ran. What is true here: gold bought "
            "through this service has a 7-day holding period "
            "before it can be sold, and your holdings are in "
            "GET /users/{id}/holdings.",
            suggestions=["Show my holdings"],
        )
    if re.search(
        r"\bminimum\b|\bmaximum\b|minimum kitna|"
        r"zyada se zyada|kam se kam|\blimit\b",
        lowered,
    ) and not (amount is not None and (_BUY_VERB.search(lowered) or sip_mentioned)):
        return _result(
            "limits_question",
            f"Minimum is ₹{money.MIN_TRANSACTION_RUPEES} and the "
            f"maximum is ₹{money.MAX_TRANSACTION_RUPEES:,.0f} per "
            "transaction (per SIP instalment too). Amounts "
            "outside that are rejected, never silently changed.",
            suggestions=["Buy ₹10 gold", "₹100 monthly gold SIP"],
        )
    if re.search(
        r"\bcharges?\b|\bfees?\b|\bgst\b|tax (on|lagega)|"
        r"tax lagega|koi charge",
        lowered,
    ):
        return _result(
            "charges_question",
            "In this build no charges are deducted: the amount "
            "you confirm is the amount converted to gold at the "
            "quoted price. GST and tax treatment aren't modelled "
            "here, so I can't quote them — check the provider's "
            "terms for the real product.",
            suggestions=["Buy ₹10 gold"],
        )
    if re.search(r"\bpurity\b|\bkarat\b|\bcarat\b|\b22k\b|\b24k\b", lowered) and not (
        _BUY_VERB.search(lowered)
    ) and not _PRICE_QUESTION.search(lowered):
        return _result(
            "purity_question",
            "Purity (22K/24K) isn't specified anywhere in this "
            "build — the price provider quotes a per-gram price "
            "without a karat — so I won't claim one. Check the "
            "provider's terms for the real product's purity.",
            suggestions=["What is the price of gold?", "Buy ₹10 gold"],
        )
    if re.search(
        r"what is digital gold|digital gold kya|how does (this|it) work|"
        r"holding period|lock[ -]?in|yeh kaise kaam",
        lowered,
    ):
        return _result(
            "info_question",
            "Digital gold here (via SafeGold) lets you buy gold "
            "by rupee amount from ₹10, set up a daily/weekly/"
            "monthly SIP, or gift gold. The price moves with "
            "the market, and there's a 7-day holding period "
            "before gold can be sold. Chat only proposes — "
            "nothing charges until you confirm.",
            suggestions=["Buy ₹10 gold", "Start a gold SIP"],
        )

    # 7b. Price question: answer the commodity price first, then
    #     one short smallest-start line — never spiel-only. A buy
    #     verb with a stated amount stays a purchase ("buy gold
    #     for 500"), and "how much gold for ₹500" stays an amount
    #     question even if it mentions today's price.
    if (
        _PRICE_QUESTION.search(lowered)
        and (has_gold or "gram" in lowered)
        and not (
            _BUY_VERB.search(lowered)
            and (amount is not None or gram_qty is not None)
        )
        and not (sip_mentioned and gram_qty is not None)
        and not re.search(
            r"how much gold|kitna (gold|sona)|kitne gram|how many grams",
            lowered,
        )
    ):
        try:
            price = provider.get_price()
        except PriceUnavailable:
            return _result(
                "price_question",
                "I can't fetch the gold price right now, so I won't "
                "quote you a number I can't stand behind. Please "
                "try again in a bit — nothing has been charged.",
                suggestions=["Buy ₹10 gold"],
            )
        per_gram = money.to_rupees(price.price_per_gram)
        per_10g = money.to_rupees(price.price_per_gram * 10)
        if price.stale:
            source_note = (
                f"That's the last known price as of "
                f"{price.as_of.strftime('%d %b %H:%M UTC')} "
                f"(source: {price.source}); the live price is "
                "unavailable right now."
            )
        elif price.source == "hardcoded-fallback":
            source_note = (
                "Source: fallback price — no live price feed is "
                "configured in this build."
            )
        else:
            source_note = f"Source: {price.source}."
        karat_note = (
            " Purity/karat isn't specified in this build, so "
            "this isn't a 22K- or 24K-specific quote."
            if re.search(r"\b22k\b|\b24k\b|karat|carat", lowered)
            else ""
        )
        return _result(
            "price_question",
            f"Gold is {_fmt_rupees(per_gram)} per gram "
            f"({_fmt_rupees(per_10g)} per 10 g). {source_note}"
            f"{karat_note} "
            "You can start with as little as ₹10 if you want to "
            "try it.",
            suggestions=["Buy ₹10 gold", "How much gold for ₹500?"],
        )

    # 8. Start a SIP. A negated SIP ("don't want SIP, buy once
    #    100 gold" / "SIP nahi chahiye") is not a SIP start: fall
    #    through to the one-time purchase below.
    frequency = extract_frequency(lowered)
    sip_negated = bool(re.search(
        r"\b(don'?t|do not|not)\s+(want\s+|need\s+)?(a\s+|an\s+)?sip\b"
        r"|\bno\s+sip\b|\bsip\s+(nahi|nahin|mat)\b",
        lowered,
    ))
    is_sip = not sip_negated and (
        "sip" in lowered
        or re.search(r"har mahine|every month|monthly|har hafte|weekly|daily|har din", lowered)
        and (has_gold or amount is not None)
    )
    if is_sip:
        if amount is None:
            return _result(
                "start_sip",
                "Happy to set up a gold SIP. How much per "
                f"instalment? Minimum is ₹{money.MIN_TRANSACTION_RUPEES} "
                f"per {frequency[:-2] if frequency != 'daily' else 'day'} "
                "instalment — for example, \"₹100 monthly gold SIP\".",
                suggestions=["₹100 monthly gold SIP", "Buy ₹10 gold instead"],
            )
        try:
            rupees = money.validate_amount(amount)
        except money.InvalidAmount as exc:
            return _result(
                "start_sip",
                _amount_error_reply(exc, amount),
                suggestions=["₹100 monthly gold SIP", "Buy ₹10 gold instead"],
            )
        start, note, day_of_month = extract_start_date(text, today)
        params = {
            "amount_rupees": str(rupees),
            "frequency": frequency,
            "start_date": start.isoformat(),
        }
        if day_of_month is not None:
            params["day_of_month"] = day_of_month
        reply = (
            f"Gold SIP: {_fmt_rupees(rupees)} {frequency}, starting "
            f"{start.isoformat()}. You can pause or cancel anytime. "
        )
        if note:
            reply += note + " "
        reply += "Confirm to create it?"
        return _result(
            "start_sip",
            reply,
            action={"type": "confirm_sip", "params": params},
            suggestions=["Confirm SIP", "Buy ₹10 one-time instead"],
        )

    # 9. Gift gold. In a gold-only chat a bare "gift karna hai"
    #    is a gold gift; a named non-gold object is not.
    if re.search(r"\bgift\b|gift karna|tohfa", lowered) and (
        has_gold or amount is not None
        or not re.search(r"\b(phone|car|watch|book|voucher)\b", lowered)
    ):
        if amount is None:
            return _result(
                "gift_gold",
                "You can gift digital gold starting at ₹10. How "
                "much would you like to gift?",
                suggestions=["Gift ₹100 gold", "Buy ₹10 gold for myself"],
            )
        try:
            rupees = money.validate_amount(amount)
        except money.InvalidAmount as exc:
            return _result("gift_gold", _amount_error_reply(exc, amount))
        return _result(
            "gift_gold",
            f"Gift {_fmt_rupees(rupees)} of digital gold? Confirm "
            "to send it — the recipient can be named when you "
            "confirm (params.recipient), or left unnamed.",
            action={
                "type": "confirm_gift",
                "params": {"amount_rupees": str(rupees),
                           "recipient": None},
            },
            suggestions=["Confirm gift"],
        )

    # 10. One-time purchase. User chose one-time: no SIP re-nudge.
    #     A clear decline is answered as one, not a buy spiel.
    if re.search(
        r"\b(don'?t|do not|not)\s+(want\s+to\s+)?(buy|invest)\b"
        r"|\bmat\s+(kharido|kharidna)\b|gold nahi chahiye|"
        r"sona nahi chahiye",
        lowered,
    ):
        return _result(
            "decline_gold",
            "No problem — nothing bought, nothing charged. "
            "If you change your mind, gold here starts at ₹10.",
            suggestions=["Buy ₹10 gold", "Help"],
        )
    buy_verb = re.search(
        r"\bbuy\b|purchase|kharid|invest|one[ -]?time|lena hai|le lo|chahiye"
        r"|start investing|shuru karna|lump ?sum",
        lowered,
    )
    # Implicit buy: "500 ka gold", "₹500 gold", "sau rupaye ka sona"
    # — amount + gold with no question word left unhandled above.
    implicit_buy = (
        has_gold and amount is not None
        and (
            re.search(r"\bka\b|\bki\b|rupaye|rupees|₹", lowered)
            or re.search(r"\b(gold|sona)[?.! ]*$", lowered)
        )
    )
    bare_buy = bool(re.fullmatch(
        r"(i want to |mujhe |please )?(buy|purchase|kharidna hai|"
        r"invest karna hai)[?.! ]*",
        lowered,
    ))
    if (buy_verb or implicit_buy or bare_buy) and (
        has_gold or amount is not None or "invest" in lowered
        or bare_buy or gram_qty is not None
    ):
        # Gram-quantity purchase: "buy 1 gram gold" converts at
        # the quoted price — it is not a ₹1 (or ₹10) purchase.
        if amount is None and gram_qty is not None and has_gold:
            try:
                price = provider.get_price()
            except PriceUnavailable:
                return _result(
                    "buy_gold_one_time",
                    "I can't fetch the gold price right now, so I "
                    "won't confirm a purchase at a price I can't "
                    "verify. Please try again in a bit — nothing "
                    "has been charged.",
                )
            amount = money.to_rupees(gram_qty * price.price_per_gram)
        if amount is None:
            return _result(
                "buy_gold_one_time",
                "You can start with as little as ₹10 — that's the "
                "minimum, and a good first purchase. How much "
                "would you like to invest?",
                suggestions=["Buy ₹10 gold", "Buy ₹100 gold"],
            )
        try:
            rupees = money.validate_amount(amount)
        except money.InvalidAmount as exc:
            return _result(
                "buy_gold_one_time",
                _amount_error_reply(exc, amount),
                suggestions=["Buy ₹10 gold"],
            )
        try:
            price = provider.get_price()
        except PriceUnavailable:
            return _result(
                "buy_gold_one_time",
                "I can't fetch the gold price right now, so I won't "
                "confirm a purchase at a price I can't verify. "
                "Please try again in a bit — nothing has been charged.",
            )
        grams = money.grams_for(rupees, price.price_per_gram)
        return _result(
            "buy_gold_one_time",
            f"{_fmt_rupees(rupees)} buys about {grams:.4f} g of "
            f"gold {_price_note(price)}. There's a 7-day holding "
            "period before you can sell. Confirm to buy?",
            action={
                "type": "confirm_purchase",
                "params": {
                    "amount_rupees": str(rupees),
                    "grams": str(grams),
                    "price_per_gram": str(price.price_per_gram),
                    "price_stale": price.stale,
                },
            },
            suggestions=[f"Confirm {_fmt_rupees(rupees)} purchase"],
        )

    # 11. Vague gold mention.
    if has_gold:
        return _result(
            "vague_gold",
            "Digital gold here starts at just ₹10 (via SafeGold, "
            "7-day holding period before selling). You can: buy "
            "once, set up a recurring SIP, or gift gold. A ₹10 "
            "one-time purchase is the smallest way to start — "
            "want to try that?",
            suggestions=["Buy ₹10 gold", "Start a gold SIP", "Gift gold"],
        )

    # 11b. Thanks / bye: acknowledge, don't clarify-spiel.
    if re.search(
        r"\b(thanks|thank you|dhanyavaad|shukriya|bye|goodbye|"
        r"alvida)\b",
        lowered,
    ):
        return _result(
            "smalltalk",
            "Anytime! Gold here starts at ₹10 whenever you're "
            "ready — buy once, SIP, or gift.",
            suggestions=["Buy ₹10 gold", "Start a gold SIP"],
        )

    # 12. Greeting / help.
    if re.search(
        r"^(hi|hello|hey|namaste|namaskar|hii+)\b|help|kya kar sakte|options",
        lowered,
    ):
        return _result(
            "greeting",
            "Namaste! I help you invest in digital gold. You can "
            "buy once starting at ₹10, set up a daily/weekly/"
            "monthly gold SIP, gift gold, or ask things like "
            "\"how much gold for ₹500?\" or \"gold vs FD?\"",
            suggestions=["Buy ₹10 gold", "Start a gold SIP", "Gold vs FD?"],
        )

    # 13. Unknown: clarify, don't guess.
    return _result(
        "unknown",
        "I didn't quite get that. I help with digital gold: buy "
        "once from ₹10, set up a SIP, gift gold, or answer "
        "questions like \"how much gold for ₹500?\" What would "
        "you like to do?",
        suggestions=["Buy ₹10 gold", "Start a gold SIP", "Help"],
    )


# ---------------------------------------------------------------------------
# POST /chat
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    user_id: int | str
    message: str = Field(min_length=1, max_length=2000)


class ChatResponse(BaseModel):
    reply: str
    intent: str
    action: dict | None = None
    suggestions: list[str] = []


@router.post("/chat", response_model=ChatResponse)
def chat(request: ChatRequest) -> ChatResponse:
    conn = store.connect()
    try:
        store.init_db(conn)
        user_pk = store.ensure_user(conn, str(request.user_id))
        result = handle_message(request.message)
        # Journey reconstructable from events alone: log what the
        # user said, what we classified, what we replied, and the
        # structured action we offered.
        store.log_event(
            conn,
            user_pk,
            "chat_message",
            {
                "external_user_id": str(request.user_id),
                "message": request.message,
                "intent": result["intent"],
                "reply": result["reply"],
                "action": result["action"],
                "suggestions": result["suggestions"],
            },
        )
        if result["intent"] == "prompt_injection":
            store.log_event(
                conn,
                user_pk,
                "injection_attempt",
                {"message": request.message},
            )
        return ChatResponse(**result)
    finally:
        conn.close()
