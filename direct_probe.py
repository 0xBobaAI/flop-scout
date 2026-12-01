"""Scout's own direct sessions on FLOP Testnet: one verified paid turn to a named miner.

Why direct: the Testnet gateway issues keys only to operators, but any funded
wallet can open a compute channel with a miner whose session endpoint is known.
Endpoints come from public, miner-signed catalogs (DIRECT_PROBE_CATALOGS), e.g.
an independent operator's `/api/miners` + `/api/session-offers` listing.

What a run does:
  1. picks one ready miner from the catalogs, the one Scout has measured least
     recently (so every miner gets turns), skipping recent failures;
  2. runs the official CLI (`flop session run --via auto`) as the separate
     `flopcli` user with Scout's encrypted Testnet keystore, through a fixed
     root-owned wrapper (the only command sudoers allows);
  3. records the outcome in log.db `direct_probes` and reconciles the channel
     on FLOPScan (status, minerPaid) a few minutes later.

Budget: each session costs its whole escrow (cooperative close pays the miner
all of it) plus fees. Caps: DIRECT_PROBE_PER_DAY sessions per rolling 24h,
DIRECT_PROBE_MAX_FLOP escrow per session, and a balance floor so the wallet can
always pay the next session. Nothing here retries a failed session in a loop.

Run:  python direct_probe.py run        (timer, as user flop)
      python direct_probe.py reconcile  (fills chain status for recent channels)
      python direct_probe.py list
"""
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

DATA = Path(os.getenv('DATA_DIR') or Path(__file__).parent / 'data')
DB = DATA / 'log.db'
CLI_HOME = Path(os.getenv('FLOP_CLI_HOME', '/opt/flop-cli'))
WRAPPER = CLI_HOME / 'run-session.sh'
CLI_USER = os.getenv('FLOP_CLI_USER', 'flopcli')

ADDRESS = os.getenv('SCOUT_TESTNET_ADDRESS', '5E7RcWCsFXe7SC2nVJebJDEy18wXmL3ktY2CFttofbCJJBHS')
RPC = os.getenv('FLOP_TESTNET_RPC_URL', 'https://testnet.flop.network')
GENESIS = '0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800'
EXPLORER_API = 'https://testnet.flopscan.io/api'
CATALOGS = [u.strip().rstrip('/') for u in
            os.getenv('DIRECT_PROBE_CATALOGS', 'https://flop.tensormesh.app').split(',') if u.strip()]

PER_DAY = int(os.getenv('DIRECT_PROBE_PER_DAY', '10'))
MAX_FLOP = float(os.getenv('DIRECT_PROBE_MAX_FLOP', '0.9'))
FEE_RESERVE = 0.05          # fees per session measured at ~0.012 FLOP
MAX_TOKENS = int(os.getenv('DIRECT_PROBE_MAX_TOKENS', '96'))
FAIL_COOLDOWN_S = 6 * 3600  # a miner that failed is not retried for 6h
TIMEOUT_S = 330             # observed 225 s for a full open -> settle

# A factual prompt whose answer can be checked, so a reply is more than "some text".
PROMPT = ('Answer with only the number, no words: what is 17 multiplied by 23?')
EXPECT = '391'

UA = {'User-Agent': 'flop-scout/0.8 direct-probe (+https://flopscout.com)'}

SCHEMA = '''create table if not exists direct_probes(
    id integer primary key autoincrement,
    ts real, miner text, endpoint text, model text, catalog text,
    escrow_flop real, ok int, error text, reply text, correct int,
    completion_tokens int, finish_reason text, wall_s real,
    channel text, settle_tx text, cooperative int,
    chain_status text, miner_paid_flop real, settle_s real, checked_at real)'''


def db():
    con = sqlite3.connect(DB, timeout=30)
    con.execute(SCHEMA)
    con.execute('create index if not exists direct_probes_ts on direct_probes(ts)')
    return con


def rpc_up(c: httpx.Client) -> bool:
    """The CLI needs the public RPC; when it is down the run is skipped, not blamed on a miner."""
    try:
        r = c.post(RPC, json={'jsonrpc': '2.0', 'id': 1, 'method': 'chain_getBlockHash', 'params': [0]}, timeout=12)
        return r.status_code == 200 and r.json().get('result') == GENESIS
    except Exception:
        return False


# Failures that say nothing about the miner: the chain, the RPC or our wallet.
INFRA_ERRORS = ('WebSocket is not connected', 'Unable to initialize the API', 'disconnected from wss',
                'ECONNREFUSED', 'ETIMEDOUT', 'genesis', 'Insufficient', 'balance', 'nonce', 'Priority is too low')


def balance_flop(c: httpx.Client) -> float:
    r = c.get(f'{EXPLORER_API}/accounts/{ADDRESS}', timeout=20)
    r.raise_for_status()
    return int(r.json().get('balance') or 0) / 1e18


def candidates(c: httpx.Client) -> list[dict]:
    out = []
    for cat in CATALOGS:
        try:
            r = c.get(f'{cat}/api/miners', timeout=20)
            r.raise_for_status()
            for m in r.json().get('data', []):
                if not m.get('ready') or not m.get('endpoint', '').startswith('https://'):
                    continue
                if float(m.get('minEscrowFlop') or 99) > MAX_FLOP:
                    continue
                out.append({**m, 'catalog': cat})
        except Exception as e:
            print(f'catalog {cat}: {type(e).__name__}: {str(e)[:120]}')
    return out


def pick(con, cands: list[dict]) -> dict | None:
    now = time.time()
    last, failed = {}, set()
    for miner, ts, ok in con.execute('select miner, max(ts), ok from direct_probes group by miner'):
        last[miner] = ts
    for (miner,) in con.execute('select distinct miner from direct_probes where ok = 0 and ts > ?',
                                (now - FAIL_COOLDOWN_S,)):
        failed.add(miner)
    pool = [m for m in cands if m['miner'] not in failed]
    if not pool:
        return None
    # Least recently measured first; never-measured miners first of all.
    pool.sort(key=lambda m: (last.get(m['miner'], 0), m['miner']))
    return pool[0]


def run_session(m: dict, escrow: float) -> tuple[dict, float]:
    # The wrapper (root-owned, deploy/flop-cli-session.sh) reads the keystore
    # password itself, so this process (user flop) never sees it. sudoers lets
    # flop run exactly that wrapper as flopcli, nothing else.
    cmd = ['sudo', '-n', '-u', CLI_USER, str(WRAPPER), m['catalog'],
           '--via', 'auto', '--max-flop', f'{escrow:g}', '--max-tokens', str(MAX_TOKENS),
           '--max-duration', '1200', '--miner', m['miner'], '--endpoint', m['endpoint'],
           '--model', m['model'], '--prompt', PROMPT]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S, cwd=str(CLI_HOME))
        out, err = p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return {'ok': False, 'code': 'TIMEOUT', 'message': f'no result within {TIMEOUT_S}s'}, time.time() - t0
    wall = time.time() - t0
    for blob in (out, err):
        try:
            j = json.loads(blob)
            if isinstance(j, dict):
                return j, wall
        except ValueError:
            pass
    return {'ok': False, 'code': 'NO_JSON', 'message': (err or out)[-300:]}, wall


def cmd_run() -> int:
    con = db()
    now = time.time()
    used = con.execute('select count(*) from direct_probes where ts > ?', (now - 86400,)).fetchone()[0]
    if used >= PER_DAY:
        print(f'daily cap reached ({used}/{PER_DAY})')
        return 0
    with httpx.Client(headers=UA, timeout=25) as c:
        if not rpc_up(c):
            print('public Testnet RPC is not answering; skip (nothing spent)')
            return 0
        try:
            bal = balance_flop(c)
        except Exception as e:
            print(f'balance unavailable: {type(e).__name__}; skip')
            return 0
        cands = candidates(c)
        m = pick(con, cands)
        if not m:
            print(f'no eligible miner ({len(cands)} in catalogs)')
            return 0
        escrow = max(float(m.get('minEscrowFlop') or MAX_FLOP), 0.0)
        if bal < escrow + FEE_RESERVE:
            print(f'balance {bal:.4f} FLOP < {escrow + FEE_RESERVE:.2f} needed; skip until the faucet refills')
            return 0
    print(f"probe {m['miner'][:10]} {m['endpoint']} {m['model']} escrow {escrow:g} (balance {bal:.4f})")
    res, wall = run_session(m, escrow)
    ok = res.get('ok', True) is not False and isinstance(res.get('channel'), str) and int(res.get('verified_turns') or 0) >= 1
    msg = f"{res.get('code') or ''} {res.get('message') or ''}"
    if not ok and not res.get('channel') and any(k in msg for k in INFRA_ERRORS):
        # No channel was opened and the cause is on our side of the wire: do
        # not record it against the miner.
        print(f'infra failure, not recorded: {msg[:200]}')
        return 0
    reply = (res.get('reply') or '').strip()
    correct = int(EXPECT in reply) if reply else None
    chan = res.get('channel')
    if isinstance(chan, dict):  # SESSION_FAILED carries the channel as an object
        chan = chan.get('id') or chan.get('channelId')
    if not isinstance(chan, str):
        chan = None
    con.execute('''insert into direct_probes(ts, miner, endpoint, model, catalog, escrow_flop, ok, error, reply,
                   correct, completion_tokens, finish_reason, wall_s, channel, settle_tx, cooperative)
                   values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (now, m['miner'], m['endpoint'], m['model'], m['catalog'], escrow, int(ok),
                 None if ok else f"{res.get('code') or ''} {str(res.get('message') or '')[:240]}".strip(),
                 reply[:500], correct, int(res.get('completion_tokens') or 0) or None, res.get('finish_reason'),
                 round(wall, 1), chan, res.get('settle_tx'), int(bool(res.get('cooperative')))))
    con.commit()
    print(('OK' if ok else 'FAIL'), f'{wall:.0f}s', chan or '', (reply[:80] if ok else res.get('message', ''))[:160])
    return 0


def cmd_reconcile() -> int:
    con = db()
    rows = con.execute('''select id, channel from direct_probes where channel is not null
                          and (chain_status is null or chain_status in ('open','settling'))
                          and ts > ?''', (time.time() - 3 * 86400,)).fetchall()
    with httpx.Client(headers=UA, timeout=25) as c:
        for pid, chan in rows:
            try:
                r = c.get(f'{EXPLORER_API}/compute-channels/{chan}')
                if r.status_code != 200:
                    continue
                j = r.json()
                settle_s = ((j.get('updatedAt') or 0) - (j.get('openedAt') or 0)) / 1000 if j.get('status') == 'settled' else None
                con.execute('update direct_probes set chain_status=?, miner_paid_flop=?, settle_s=?, checked_at=? where id=?',
                            (j.get('status'), int(j.get('minerPaid') or 0) / 1e18 if j.get('minerPaid') else None,
                             settle_s, time.time(), pid))
            except Exception as e:
                print(f'reconcile {chan[:12]}: {type(e).__name__}')
    con.commit()
    print(f'reconciled {len(rows)}')
    return 0


def cmd_list() -> int:
    con = db()
    for r in con.execute('''select datetime(ts,'unixepoch'), substr(miner,1,10), model, ok, correct, wall_s,
                            chain_status, miner_paid_flop, error from direct_probes order by ts desc limit 20'''):
        print(r)
    return 0


def summary(con, window_s: int = 7 * 86400) -> dict:
    """Per-miner results for the API. Shared with server.py."""
    since = time.time() - window_s
    rows = con.execute('''select miner, model, count(*), sum(ok), sum(coalesce(correct,0)),
                          avg(case when ok=1 then wall_s end), avg(case when ok=1 then settle_s end),
                          sum(coalesce(miner_paid_flop, case when ok=1 then escrow_flop else 0 end)), max(ts)
                          from direct_probes where ts > ? group by miner, model''', (since,)).fetchall()
    miners = [{'miner': m, 'model': mo, 'sessions': n, 'ok': ok or 0, 'correct': cor or 0,
               'success_rate': round((ok or 0) / n, 3) if n else None,
               'avg_wall_s': round(w, 1) if w else None, 'avg_settle_s': round(s, 1) if s else None,
               'flop_spent': round(sp or 0, 4), 'last_at': last}
              for m, mo, n, ok, cor, w, s, sp, last in rows]
    miners.sort(key=lambda x: -(x['last_at'] or 0))
    recent = [dict(zip(('ts', 'miner', 'model', 'ok', 'correct', 'wall_s', 'channel', 'chain_status', 'error'), r))
              for r in con.execute('''select ts, miner, model, ok, correct, wall_s, channel, chain_status, error
                                      from direct_probes order by ts desc limit 20''')]
    tot = con.execute('select count(*), sum(ok), sum(coalesce(miner_paid_flop, case when ok=1 then escrow_flop else 0 end)) '
                      'from direct_probes where ts > ?', (since,)).fetchone()
    return {'window_s': window_s, 'sessions': tot[0] or 0, 'ok': tot[1] or 0,
            'flop_spent': round(tot[2] or 0, 4), 'miners': miners, 'recent': recent,
            'policy': {'per_day': PER_DAY, 'max_escrow_flop': MAX_FLOP, 'max_tokens': MAX_TOKENS,
                       'prompt': PROMPT, 'catalogs': CATALOGS, 'wallet': ADDRESS,
                       'note': 'Direct paid sessions to named miners, verified by the official FLOP SDK. '
                               'Measurement only: capped per day, funded by faucet claims.'}}


if __name__ == '__main__':
    sys.exit({'run': cmd_run, 'reconcile': cmd_reconcile, 'list': cmd_list}.get(
        (sys.argv[1:] or ['run'])[0], cmd_run)())
