// Preloaded via NODE_OPTIONS="--import /opt/flop-cli/relay-hook.mjs" when
// FLOP_MINER_RELAY_ORIGIN and FLOP_MINER_RELAY_MINER are set by run-session.sh.
// Rewrites https://<origin>/session/<op> -> https://<origin>/api/miner-session/<miner>/session/<op>
// while leaving signSessionRequest's signed path (/session/<op>) untouched.
const origin = process.env.FLOP_MINER_RELAY_ORIGIN?.replace(/\/+$/, "");
const miner = process.env.FLOP_MINER_RELAY_MINER;

if (origin && miner && /^[1-9A-HJ-NP-Za-km-z]{45,50}$/.test(miner)) {
  const realFetch = globalThis.fetch;
  globalThis.fetch = (input, init) => {
    const raw = typeof input === "string" ? input : (input instanceof URL ? input.toString() : input?.url);
    if (typeof raw === "string") {
      try {
        const u = new URL(raw);
        if (u.origin === origin && !u.search && !u.hash && /^\/session\/[a-z-]+$/.test(u.pathname)) {
          return realFetch(`${origin}/api/miner-session/${miner}${u.pathname}`, init);
        }
      } catch {}
    }
    return realFetch(input, init);
  };
}
