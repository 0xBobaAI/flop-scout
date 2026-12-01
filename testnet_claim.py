"""Claim Testnet FLOP for Scout's own server wallet (run by a systemd timer).

Faucet rules (GET /limits, Dec 2026): a wallet's first agent claim grants 1
FLOP; later refills grant 10 FLOP once the previous grant was spent on
inference (`rolloverRequiresSpend`), at most 10 FLOP per rolling 24h. Scout's
direct sessions (direct_probe.py) are that spend.

A claim whose outcome is unknown (faucet_busy, 5xx, timeout) is retried with
the SAME nonce, which the faucet treats as a status check and never pays twice.
The pending nonce is kept in data/testnet_claim.json until a final answer.

Wallet: /etc/flop-scout-testnet-wallet.json (chmod 600, never in git).
"""
import json
import os
import sys
import time
from pathlib import Path

import httpx
from substrateinterface import Keypair

WALLET = os.getenv('FLOP_TESTNET_WALLET', '/etc/flop-scout-testnet-wallet.json')
FAUCET = os.getenv('FLOP_TESTNET_FAUCET_URL', 'https://faucet.flop.network').rstrip('/')
GENESIS = '0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800'
STATE = Path(os.getenv('DATA_DIR') or Path(__file__).parent / 'data') / 'testnet_claim.json'
UA = {'User-Agent': 'flop-scout/0.8 (+https://flopscout.com)'}
# Refusals that will not change by asking again with the same nonce.
FINAL_REFUSALS = {'agent_spend_missing', 'agent_daily_cap', 'daily_cap', 'claim_signature_invalid',
                  'address_cooldown', 'ip_cooldown', 'bad_request'}


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(s: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s))


def main() -> int:
    w = json.load(open(WALLET))
    kp = Keypair.create_from_mnemonic(w['mnemonic'], ss58_format=42)
    if kp.ss58_address != w.get('address', kp.ss58_address):
        print('wallet file address mismatch', file=sys.stderr)
        return 2
    st = load_state()
    if st.get('retry_after', 0) > time.time():
        print(f"waiting for Retry-After until {time.strftime('%H:%M UTC', time.gmtime(st['retry_after']))}")
        return 0
    with httpx.Client(timeout=45, headers=UA) as c:
        ch = c.get(f'{FAUCET}/chain').json()
        if ch.get('network') != 'testnet' or ch.get('genesisHash') != GENESIS:
            print(f'faucet serves {ch.get("network")} {ch.get("genesisHash")}; stop')
            return 1
        status = (c.get(f'{FAUCET}/limits').json().get('faucet') or {}).get('status')
        if status != 'open' and not st.get('nonce'):
            print(f'faucet status {status}; skip')
            return 0
        nonce = st.get('nonce') or str(int(time.time() * 1000))
        save_state({'nonce': nonce, 'sent_at': time.time()})
        msg = f'flop-faucet-agent/v1|{GENESIS}|{kp.ss58_address}|{nonce}'
        sig = '0x' + kp.sign(msg.encode('utf-8')).hex()
        try:
            r = c.post(f'{FAUCET}/v1/testnet/agent-claims',
                       json={'address': kp.ss58_address, 'nonce': nonce, 'signature': sig})
        except httpx.HTTPError as e:
            print(f'outcome unknown ({type(e).__name__}); nonce {nonce} kept for the next run')
            return 0
        try:
            j = r.json()
        except ValueError:
            j = {'error': r.text[:200]}
        reason = j.get('reason') or ''
        if r.status_code < 300 and j.get('success'):
            print(f'OK +{j.get("amount")} FLOP to {kp.ss58_address} tx {j.get("txHash")} ({j.get("status")})')
            save_state({})
        elif r.status_code >= 500 or reason in ('faucet_busy', 'signing_held', 'indexer_unavailable', 'grant_pending'):
            ra = float(j.get('retryAfterSeconds') or r.headers.get('retry-after') or 0)
            save_state({'nonce': nonce, 'sent_at': time.time(), 'retry_after': time.time() + ra if ra else 0})
            print(f'not final ({r.status_code} {reason}); same nonce next run')
        else:
            # A final refusal consumes nothing; the next attempt uses a new nonce.
            save_state({'retry_after': time.time() + float(j.get('retryAfterSeconds') or 0)} if j.get('retryAfterSeconds') else {})
            tag = 'final' if reason in FINAL_REFUSALS else 'refused'
            print(f'{tag} {r.status_code}: {reason} {j.get("error") or ""}'.strip())
    return 0


if __name__ == '__main__':
    sys.exit(main())
