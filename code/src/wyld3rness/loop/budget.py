"""The budget: each model call made through it reserves its worst case first; a call that does not fit is never made.

    reserve(model, prompt, output cap)
        worst case = (UTF-8 bytes of the prompt and the output schema + template tokens) x input price
                     + output cap x output price
        ├─ spent + held + worst case ≤ limit ─► a Reservation; the call may run
        └─ over the limit, no price for the model, or a tokenizer not known to be byte-level
                                       ─► BudgetExceeded: the loop ends in the safe state
    settle(reservation, input, output, cached input) ─► the real cost (trace.prices.call_cost) replaces the reservation
                                                         └─► on_charge(charge): the agent records it (its event log)

Why the bytes bound the tokens: byte-level tokenizers (Qwen's among them) never
make more tokens than a text has bytes, so the bound is an upper bound by
construction, with nothing to install and nothing to keep in step with the
model server. It overestimates, by about three times on the decider's prompts
(the first build's research log, entry 014, tag `archive/part-07`). The chat template adds a few tokens of its own, and
`template_tokens` allows twice what entry 014 measured. A
tokenizer that is not byte-level breaks the bound, so the price table says
which ones are (`byte_level`), and any other model is refused. A hosted API
bills the output schema as input tokens, so its bytes are counted too; Ollama
enforces the schema without sending it, so for a local model that part only
overestimates. The limit holds only
while both bounds hold: `settle` charges the tokens the reply reports, with no
cap, so a model server that ignores the output cap can spend past it.

Why a reservation and not a report: cost read from a trace is known after the
money is gone. An unknown price refuses the call, and unknown token counts in
the reply settle at the reservation, never at zero. Only the calls made
through this port are budgeted. The model gateway in front of every call caps
each caller's tokens as a backstop; the per-incident limit is enforced here.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from wyld3rness.trace.prices import ModelPrice, call_cost, price_for

TEMPLATE_TOKENS = 16  # twice the chat template's own tokens, as measured in the first build (entry 014)


class BudgetExceeded(Exception):
    """A call was refused before it ran: over the incident's limit, or no price for its model."""


@dataclass(frozen=True)
class Reservation:
    """The worst case held for one call until it settles."""

    model: str
    usd: float


@dataclass(frozen=True)
class Charge:
    """One settled call: what was reserved, what it cost, and the tokens it reported (None when not reported)."""

    model: str
    reserved_usd: float
    cost_usd: float
    input_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int | None  # of input_tokens, the ones read from the prompt cache


@dataclass
class Budget:
    """One incident's model budget, in US dollars at the reference prices. Single-threaded, like the loop."""

    limit_usd: float
    prices: Sequence[ModelPrice]
    template_tokens: int = TEMPLATE_TOKENS
    # Called once per settled call, after it is counted, so a write that fails can never leave a call
    # unbudgeted. If the agent's record of it fails (its event log cannot be written), the call's
    # caller fails too: an agent that cannot record its steps must not act on a reply.
    on_charge: Callable[[Charge], None] = lambda charge: None
    held_usd: float = 0.0
    charges: list[Charge] = field(default_factory=list)

    @property
    def spent_usd(self) -> float:
        """The settled cost so far."""
        return sum(c.cost_usd for c in self.charges)

    def _price(self, model: str) -> ModelPrice:
        """The model's price; matched case-insensitively, as the price table defines names."""
        price = price_for(self.prices, model)
        if price is None:
            raise BudgetExceeded(f"no reference price for {model}: an unpriced call is refused")
        return price

    def worst_case(self, model: str, prompt: str, max_output_tokens: int, schema: str = "") -> float:
        """The most this call can cost, with `schema` the output schema as sent (JSON). Pure, given the price table."""
        p = self._price(model)
        if not p.byte_level:
            raise BudgetExceeded(
                f"{model}: its tokenizer is not known to be byte-level, so no worst case can be reserved"
            )
        input_bound = len(prompt.encode()) + len(schema.encode()) + self.template_tokens
        return call_cost(p, input_bound, max_output_tokens)  # no cache reads assumed: an upper bound

    def reserve(self, model: str, prompt: str, max_output_tokens: int, schema: str = "") -> Reservation:
        """Hold the call's worst case, or raise `BudgetExceeded` if it does not fit what is left."""
        cost = self.worst_case(model, prompt, max_output_tokens, schema)
        left = self.limit_usd - self.spent_usd - self.held_usd
        if cost > left:
            raise BudgetExceeded(
                f"{model}: worst case ${cost:.6f} does not fit the ${left:.6f} left of ${self.limit_usd}"
            )
        self.held_usd += cost
        return Reservation(model, cost)

    def settle(
        self,
        reservation: Reservation,
        input_tokens: int | None,
        output_tokens: int | None,
        cached_input_tokens: int | None = None,
    ) -> Charge:
        """Replace the reservation with the call's real cost; unknown counts are charged the reservation.

        Cache reads are priced at the table's cache price, so a call settles at
        or below what it would cost uncached; the worst case reserved before it
        ran prices every input token as uncached, so it stays an upper bound.
        """
        p = self._price(reservation.model)
        if input_tokens is None or output_tokens is None:
            cost = reservation.usd
        else:
            cost = call_cost(p, input_tokens, output_tokens, cached_input_tokens)
        self.held_usd -= reservation.usd
        charge = Charge(reservation.model, reservation.usd, cost, input_tokens, output_tokens, cached_input_tokens)
        self.charges.append(charge)
        self.on_charge(charge)
        return charge
