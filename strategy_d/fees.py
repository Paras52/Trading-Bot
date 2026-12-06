"""Delta Exchange **India** BTC options PAPER estimated fee model.

Current public 2026 offer: both maker and taker 0.010% of underlying
notional PER SIDE, capped at 3.5% of that side's option premium, plus 18%
GST on actual trading fee. The promotional rate is not guaranteed for all
accounts or future dates. No account keys; these are hypothetical fees.
"""
from __future__ import annotations
from dataclasses import dataclass, asdict
import math
import os

@dataclass(frozen=True)
class OptionFeeSchedule:
    notional_pct: float = 0.010
    premium_cap_pct: float = 3.5
    gst_pct: float = 18.0
    source: str = 'DELTA_INDIA_OPTIONS_PUBLIC_2026_PROMOTIONAL_ASSUMPTION'

    def validate(self):
        vals = (self.notional_pct, self.premium_cap_pct, self.gst_pct)
        if not all(math.isfinite(v) for v in vals) or not (0 < self.notional_pct <= 1 and
            0 < self.premium_cap_pct <= 50 and 0 <= self.gst_pct <= 50):
            raise ValueError('Invalid option fee schedule; positive, finite rates required')
        return self

    @classmethod
    def from_env(cls):
        return cls(notional_pct=float(os.getenv('PAPER_OPTION_FEE_NOTIONAL_PCT', '0.010')),
                   premium_cap_pct=float(os.getenv('PAPER_OPTION_FEE_PREMIUM_CAP_PCT', '3.5')),
                   gst_pct=float(os.getenv('PAPER_OPTION_FEE_GST_PCT', '18'))).validate()

    def as_dict(self):
        return asdict(self)

@dataclass(frozen=True)
class LegFees:
    notional:float
    premium_value:float
    exchange_fee:float
    gst:float
    total:float

def option_leg_fees(btc_usd:float, premium_usd:float, qty:int,
                    contract_value:float, schedule:OptionFeeSchedule) -> LegFees:
    """For long CALL/PUT opening or selling: min(notional*rate, premium*cap).

    `premium_usd` is one BTC of premium quotation; the contract multiplier
    is the historical/public product `contract_value` BTC per contract.
    `btc_usd` is the *contemporaneous* observed BTCUSD reference price.
    Monetary output is modeled USD-denominated units, NOT actual INR debit.
    """
    schedule.validate()
    if any(not math.isfinite(x) for x in (btc_usd, premium_usd, contract_value)) or       btc_usd <= 0 or premium_usd < 0 or contract_value <= 0 or contract_value > 1 or       isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        raise ValueError('Invalid notional, premium, contract size or number of contracts')
    notional = btc_usd * qty * contract_value
    premium = premium_usd * qty * contract_value
    exchange = min(notional * schedule.notional_pct / 100,
                 premium * schedule.premium_cap_pct / 100)
    gst = exchange * schedule.gst_pct / 100
    return LegFees(notional, premium, exchange, gst, exchange + gst)
