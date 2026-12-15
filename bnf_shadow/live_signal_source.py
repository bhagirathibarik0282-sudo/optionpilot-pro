"""Bounded exact-clock three-minute producer from validated live depth events.

No DB read, interpolation, timestamp relabelling or cached minute-bar IV.
"""
from collections import OrderedDict
from dataclasses import asdict
from datetime import time, timedelta
import math
from .domain import QuadAlignSignal, integer, timestamp
from .iv_quality import PROFILE, RATE, solve_iv
from iv_crush_gate import LiveIVCrushGatekeeper, receipt_is_fresh


class LiveSignalProducer:
    def __init__(self, cfg, master):
        self.cfg, self.master = cfg, master
        self.history = OrderedDict()
        self.iv_gate = LiveIVCrushGatekeeper()
        self.opening_feed_seen = False
        self.spot_history = {}
        self.iv_gate_reason = None
        self.iv_gate_vetoes = 0
        self.strikes_by_expiry = {}
        self.contracts_by_pair = {}
        for contract in master.records.values():
            self.strikes_by_expiry.setdefault(contract.expiry_date, set()).add(contract.strike)
            self.contracts_by_pair.setdefault((contract.expiry_date, contract.strike), []).append(contract)
        self.day = None
        self.counts = {'observations': 0, 'signals': 0, 'rejected': 0, 'warmup': 0}
        self.last_reason = 'WARMUP'
        self.rejection_counts = {key: 0 for key in ["rejected_contract_identity","rejected_contract_verification","rejected_atm_selection","rejected_expiry_clock","rejected_oi","rejected_spot_clock","rejected_iv","rejected_history_candidate"]}

    def reset(self):
        self.history.clear()
        self.spot_history.clear()
        if self.iv_gate.get_anchor('BANKNIFTY') is None:
            self.opening_feed_seen = False
        self.last_reason = 'SOURCE_RESET_WARMUP'

    def status(self):
        return {**self.counts, **self.rejection_counts, 'reason': self.last_reason, 'contracts': len(self.history),
                'retained_observations': sum(len(h) for h in self.history.values()),
                'iv_gate_reason': self.iv_gate_reason, 'iv_gate_vetoes': self.iv_gate_vetoes,
                'max_contracts': 32, 'max_observations_per_contract': 256}

    def observe(self, event, tick, now):
        now = timestamp(now)
        if self.day != now.date():
            self.iv_gate.reset_daily_anchors()
            self.reset()
            self.day = now.date()
        stage = 'rejected_contract_identity'
        try:
            contract = self.master.records[event['tradingsymbol']]
            stage = 'rejected_contract_verification'
            self.master.verify(contract, now)
            stage = 'rejected_atm_selection'
            eligible = True
            try:
                self.master.verify_selection(contract, tick.spot_ltp, now)
            except ValueError:
                opening = self.iv_gate.get_anchor(contract.symbol)
                if not opening or contract.strike != opening.strike or contract.expiry_date != timestamp(opening.expiry).date():
                    raise
                eligible = False
            stage = 'rejected_expiry_clock'
            clock = event.get('signal_source')
            if type(clock) is not dict or clock.get('expiry_clock_source') != 'INDEX_EXPIRY_CLOCK':
                raise ValueError('EXPIRY_CLOCK_EVIDENCE_MISSING')
            expiry = timestamp(clock['expiry_ts'])
            if expiry.date() != contract.expiry_date: raise ValueError('EXPIRY_IDENTITY_MISMATCH')
            stage = 'rejected_oi'
            oi = integer(event['packet'].get('oi'), 'oi', 0)
            stage = 'rejected_spot_clock'
            asof = tick.exchange_ts
            context = event['market_context']
            spot_ts = timestamp(context['spot_ts'])
            if spot_ts.date() != asof.date() or not 0 <= (asof-spot_ts).total_seconds() <= 2:
                raise ValueError('OPTION_SPOT_NOT_SYNCHRONIZED')
            stage = 'rejected_iv'
            iv = solve_iv(contract.option_type, tick.ltp, tick.spot_ltp, contract.strike, asof, expiry)
            stage = 'rejected_history_candidate'
            mid = None
            if min(tick.best_bid_qty, tick.best_ask_qty) > 0 and 0 < tick.best_bid < tick.best_ask:
                mid = (tick.best_bid + tick.best_ask) / 2
            row = {'asof': asof, 'expiry': expiry, 'premium': tick.ltp, 'spot': tick.spot_ltp,
                   'spot_ts': spot_ts, 'received': tick.receive_ts, 'iv': iv, 'oi': oi, 'vwap': tick.vwap,
                   'india_vix': context.get('india_vix'), 'mid': mid}
            if time(9, 15) <= now.time() < self.iv_gate.anchor_time:
                self.opening_feed_seen = True
            # Retain one real observation per second. A repeated context tick
            # cannot move its source timestamp or manufacture a 15m baseline.
            spot_second = int(spot_ts.timestamp())
            if spot_second not in self.spot_history:
                self.spot_history[spot_second] = (spot_ts, tick.spot_ltp)
                self.spot_history.pop(spot_second - 931, None)
                if len(self.spot_history) > 931:
                    del self.spot_history[min(self.spot_history)]
            # Expire old observations against the actual consumer clock.
            since = now-timedelta(seconds=180+self.cfg.max_quote_age_sec)
            for name in list(self.history):
                h = self.history[name]
                for key in list(h):
                    if key < since: del h[key]
                if not h: del self.history[name]
            h = self.history.get(contract.tradingsymbol)
            if h and asof <= next(reversed(h)):
                self.last_reason = 'DUPLICATE_OR_OUT_OF_ORDER'; return []
            if h and next(reversed(h.values()))['expiry'] != expiry:
                h.clear()  # Changed authoritative expiry instant invalidates IV comparisons.
            if h is None:
                h = OrderedDict(); self.history[contract.tradingsymbol] = h
            h[asof] = row
            while len(h) > 256: h.popitem(last=False)
            self.history.move_to_end(contract.tradingsymbol)
            while len(self.history) > 32: self.history.popitem(last=False)
            self.counts['observations'] += 1
            candidates = self.contracts_by_pair[(contract.expiry_date, contract.strike)]
            self._capture_opening(candidates, asof, now)
            events = []
            if not eligible:
                return events  # Observe the anchor after ATM shifts, without generating a candidate.
            # Evaluate both sides when the pair completes, irrespective of arrival order.
            for selected in candidates:
                result = self._candidate(selected, asof, now)
                if result: events.append(result)
            if events:
                self.counts['signals'] += len(events); self.last_reason = 'SIGNAL_EVIDENCE_READY'
            else:
                self.counts['warmup'] += 1
            return events
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            self.counts['rejected'] += 1; self.rejection_counts[stage] += 1
            self.last_reason = 'SOURCE_EVIDENCE_REJECTED'
            return []

    def _capture_opening(self, pair, asof, now):
        # On a mid-session process start, do not silently rebase the opening.
        if not self.opening_feed_seen or self.iv_gate.get_anchor('BANKNIFTY'):
            return
        if asof.time() < self.iv_gate.anchor_time or len(pair) != 2:
            return
        rows = {c.option_type: self.history.get(c.tradingsymbol, {}).get(asof) for c in pair}
        ce, pe = rows.get('CE'), rows.get('PE')
        if not ce or not pe or ce['expiry'] != pe['expiry'] or ce['spot_ts'] != pe['spot_ts'] or ce['spot'] != pe['spot']:
            return
        if not all(receipt_is_fresh(r['asof'], r['received'], now) for r in (ce, pe)):
            return
        strike = min(self.strikes_by_expiry[pair[0].expiry_date], key=lambda n: (abs(n-ce['spot']), -n))
        if pair[0].strike != strike:
            return
        ce_iv = self._depth_iv('CE', strike, ce)
        pe_iv = self._depth_iv('PE', strike, pe)
        if ce_iv is not None and pe_iv is not None:
            self.iv_gate.update_anchor_if_needed('BANKNIFTY', now, strike, ce['spot'], ce_iv, pe_iv,
                                                 ce['premium'], pe['premium'], expiry=ce['expiry'].isoformat())

    @staticmethod
    def _depth_iv(side, strike, row):
        # The LTP can remain unchanged even while WebSocket depth is fresh.
        # Use a fresh two-sided midpoint consistently for this separate IV gate.
        if row['mid'] is None:
            return None
        try:
            return solve_iv(side, row['mid'], row['spot'], strike, row['asof'], row['expiry'])
        except ValueError:
            return None

    def check_iv_crush(self, signal, now):
        contract = signal.contract
        anchor = self.iv_gate.get_anchor(contract.symbol)
        if anchor is None:
            return False, 'VETO_NO_0918_IV_ANCHOR', {}
        pair = self.contracts_by_pair.get((contract.expiry_date, anchor.strike), ())
        exact = [c for c in pair if c.option_type == contract.option_type]
        if len(exact) != 1:
            return False, 'VETO_FIXED_CONTRACT_MISMATCH', {}
        # Use the fixed opening strike at the candidate cutoff, even if its own
        # ATM strike has changed. Never substitute the candidate's current IV.
        rows = self.history.get(exact[0].tradingsymbol, {})
        row = next((r for r in reversed(rows.values()) if r['asof'] <= signal.signal_ts), None)
        if not row or not receipt_is_fresh(row['asof'], row['received'], now):
            return False, 'VETO_MISSING_LIVE_IV', {}
        if row['expiry'].isoformat() != anchor.expiry:
            return False, 'VETO_FIXED_CONTRACT_MISMATCH', {}
        current = self.history.get(contract.tradingsymbol, {}).get(signal.signal_ts)
        if not current or not receipt_is_fresh(current['asof'], current['received'], now):
            return False, 'VETO_MISSING_LIVE_SPOT', {}
        target = current['spot_ts'] - timedelta(minutes=15)
        stamp = int(target.timestamp())
        baseline = next((obs for sec in range(stamp, stamp-6, -1)
                         if (obs := self.spot_history.get(sec)) and 0 <= (target-obs[0]).total_seconds() <= 5), None)
        move = current['spot'] - baseline[1] if baseline else None
        vix = current['india_vix']
        vix_value = None
        if isinstance(vix, dict):
            try:
                if receipt_is_fresh(timestamp(vix['observed_at']), timestamp(vix['received_at']), now):
                    vix_value = vix['price']
            except (TypeError, KeyError, ValueError, AttributeError):
                pass

        fixed_iv = self._depth_iv(contract.option_type, anchor.strike, row)
        current_iv = fixed_iv if row is current else self._depth_iv(contract.option_type, contract.strike, current)
        delta = vega = None
        if current_iv is not None:
            root_t = math.sqrt((current['expiry']-current['asof']).total_seconds() / (365*86400))
            sigma = current_iv / 100
            d1 = (math.log(current['spot']/contract.strike)+(RATE+sigma*sigma/2)*root_t**2)/(sigma*root_t)
            call_delta = (1+math.erf(d1/math.sqrt(2)))/2
            delta = call_delta if contract.option_type == 'CE' else call_delta-1
            vega = current['spot'] * math.exp(-d1*d1/2) * root_t / (100*math.sqrt(2*math.pi))
        return self.iv_gate.evaluate_entry(contract.symbol, contract.option_type, now,
            current['spot'], vix_value, fixed_iv, delta, vega, move,
            fixed_strike=anchor.strike, expiry=row['expiry'].isoformat())

    def _candidate(self, contract, asof, now):
        baseline = asof-timedelta(seconds=180)
        if baseline.date() != asof.date(): self.last_reason = 'CROSS_SESSION_BASELINE'; return None
        opposites = [c for c in self.master.records.values() if c.expiry_date == contract.expiry_date
                     and c.strike == contract.strike and c.option_type != contract.option_type]
        if len(opposites) != 1: self.last_reason = 'OPPOSITE_CONTRACT_MISSING'; return None
        opposite = opposites[0]
        own, opp = self.history.get(contract.tradingsymbol, {}), self.history.get(opposite.tradingsymbol, {})
        if any(ts not in rows for rows in (own, opp) for ts in (baseline, asof)):
            self.last_reason = 'EXACT_180S_PAIR_WARMUP'; return None
        current, old, other, other_old = own[asof], own[baseline], opp[asof], opp[baseline]
        if len({r['expiry'] for r in (current, old, other, other_old)}) != 1:
            self.last_reason = 'EXPIRY_CLOCK_CHANGED'; return None
        times = [[ts for ts in rows if baseline <= ts <= asof] for rows in (own, opp)]
        gap = max(math.ceil((xs[i]-xs[i-1]).total_seconds()) for xs in times for i in range(1,len(xs)))
        signal = QuadAlignSignal(f'live3m:{contract.instrument_token}:{asof.isoformat()}', contract, asof, baseline,
            opposite.tradingsymbol, current['premium'], current['premium']-old['premium'], current['spot'],
            current['vwap'], current['iv'], current['iv']-old['iv'], other['premium']-other_old['premium'],
            other['oi']-other_old['oi'], gap)
        try: signal.validate(self.cfg, now)
        except ValueError: self.last_reason = 'QUAD_ALIGN_NOT_QUALIFIED'; return None
        def sample(row):
            return {'asof_ts': row['asof'].isoformat(), 'quote_ts': row['asof'].isoformat(),
                    'spot_ts': row['spot_ts'].isoformat(), 'premium': row['premium'], 'spot': row['spot'], 'iv_percent': row['iv']}
        evidence = {'profile': PROFILE, 'instrument_token': contract.instrument_token, 'tradingsymbol': contract.tradingsymbol,
            'parameters': {'annual_rate': .10, 'dividend_yield': 0, 'year_days': 365, 'units': 'PERCENT_POINTS'},
            'expiry_clock_source': 'INDEX_EXPIRY_CLOCK', 'expiry_ts': current['expiry'].isoformat(),
            'current': sample(current), 'baseline': sample(old),
            'opposite': {'tradingsymbol': opposite.tradingsymbol,
                'current': {'quote_ts': asof.isoformat(), 'premium': other['premium'], 'oi': other['oi']},
                'baseline': {'quote_ts': baseline.isoformat(), 'premium': other_old['premium'], 'oi': other_old['oi']}}}
        wire = asdict(signal); wire['contract'] = contract.wire()
        wire['signal_ts'], wire['baseline_ts'] = asof.isoformat(), baseline.isoformat()
        return {'type': 'signal', 'signal': wire, 'iv_evidence': evidence}


