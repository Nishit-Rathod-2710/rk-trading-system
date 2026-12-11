"""Jev as the trader minding open positions (18 Nov meeting: "the AI should have common sense about what is
happening with the trades").

At every entry-timeframe bar close, after the fixed rules (partial booking, breakeven, trailing stop, time exit)
have run, Jev looks at each open gold trade the way a human trader would and picks one action:

  * hold       leave it to the stop and the trailing rules
  * tighten    pull the stop closer (``ai.manage.tighten_atr_mult`` ATR behind price), never looser
  * book_half  close half now and move the stop to breakeven (only for a trade in profit that has not booked yet)
  * close      close the whole trade now

Code checks every answer (``guard``): an action needs at least ``ai.manage.min_prob`` probability, and anything
that would raise risk is turned into hold. Jev can only take risk off here, never add it.
"""

from __future__ import annotations

from dataclasses import dataclass

from fxbot.ai.jev import JevClient, JevResult, choice

ACTIONS = ("hold", "tighten", "book_half", "close")
MANAGER = ("You are an experienced, disciplined gold (XAUUSD) trader minding your open trades. Think like a human "
           "trader: is the move still healthy on the higher timeframe, is price stalling at a level, is a "
           "high-impact US event from Forex Factory close, how did similar trades end on this account "
           "(past_trades), and how much open profit could you give back? Let winners run when the trend is "
           "clean; protect profit when it is not. ")


def question(ticket: int) -> dict:
    return choice(
        MANAGER + f"You are minding your open trade #{ticket} (state.positions['{ticket}']). Given how price is "
        "behaving, the higher-timeframe trend, the news calendar and your past results, what do you do with it now?",
        {
            "hold": "The trade is behaving as planned: leave it to its stop and the trailing stop.",
            "tighten": "Still valid, but momentum is fading, a level or news is close, or the trend is weakening: "
            "pull the stop closer to protect what is there.",
            "book_half": "Good profit that could give back a lot (reversal signs, range market, news ahead): "
            "close half now and make the rest risk-free.",
            "close": "The reason for the trade is gone (trend turned, strong move against, high-impact news "
            "imminent with the trade at risk): close it all now.",
        },
    )


@dataclass(frozen=True)
class ManageAnswer:
    ticket: int
    action: str  # one of ACTIONS
    probability: float
    probabilities: dict[str, float]
    note: str = ""  # why code changed Jev's action, if it did


def questions_for(tickets: list[int]) -> dict[str, dict]:
    return {f"t{t}": question(t) for t in tickets}


def guard(ticket: int, action: str, prob: float, probs: dict[str, float], pos: dict, min_prob: float) -> ManageAnswer:
    """Turn Jev's choice into a safe action for one position. ``pos`` is the position's state row."""
    if action not in ACTIONS:
        return ManageAnswer(ticket, "hold", prob, probs, f"unknown action {action!r}")
    if action != "hold" and prob < min_prob:
        return ManageAnswer(ticket, "hold", prob, probs, f"{action} only {prob:.0%} (< {min_prob:.0%})")
    if action == "book_half" and (pos.get("partial_booked") or (pos.get("open_profit_R") or 0) <= 0):
        why = "already booked half" if pos.get("partial_booked") else "not in profit"
        return ManageAnswer(ticket, "hold", prob, probs, f"book_half refused: {why}")
    return ManageAnswer(ticket, action, prob, probs)


def apply_policy(result: JevResult, positions: dict[str, dict], min_prob: float) -> list[ManageAnswer]:
    out = []
    for key, pos in positions.items():
        a = result.answers.get(f"t{key}")
        if a is None or not a.choice:
            out.append(ManageAnswer(int(key), "hold", 0.0, {}, "no answer"))
            continue
        prob = float(a.probabilities.get(a.choice, 0.0))
        out.append(guard(int(key), a.choice, prob, a.probabilities, pos, min_prob))
    return out


class JevManager:
    def __init__(self, client: JevClient, min_prob: float):
        self.client = client
        self.min_prob = min_prob

    async def review(self, state: dict, session_id: str | None = None) -> tuple[list[ManageAnswer], JevResult]:
        positions = state.get("positions") or {}
        res = await self.client.decide(state, questions_for([int(k) for k in positions]), session_id)
        return apply_policy(res, positions, self.min_prob), res


def answer_text(a: ManageAnswer) -> str:
    probs = ", ".join(f"{k} {p:.0%}" for k, p in sorted(a.probabilities.items(), key=lambda kv: -kv[1]))
    return f"Jev: {a.action} ({probs})" + (f" [{a.note}]" if a.note else "")
