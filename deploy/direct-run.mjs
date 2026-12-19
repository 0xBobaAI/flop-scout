// Direct paid session runner using @flop-labs/sdk directly so Scout captures
// rich per-miner telemetry that the CLI JSON discards:
//   - inference_ms (minerDoneMs - minerRecvMs / receipt.latencyMs)
//   - prompt_tokens, completion_tokens, tok_per_s, gN
//   - open_s, turn_s, settle_s phase breakdown
//   - leaf_version, toploc (non-zero toplocCommitmentHash)
//   - miner_paid_flop, burned_flop, cooperative, channel, settle_tx
//
// Invoked via /opt/flop-cli/run-session.sh as user flopcli:
//   node /opt/flop-cli/direct-run.mjs --miner <SS58> --endpoint <URL> --model <SLUG>
//        --max-flop <N> --max-tokens <N> --max-duration <S> --via <auto|offer|force>
//        --indexer <URL> --prompt <TEXT>
import { readFileSync } from "node:fs";

const GENESIS = "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800";
const RPC = process.env.FLOP_TESTNET_RPC_URL || "wss://testnet.flop.network";
const KEYSTORE_PATH = "/opt/flop-cli/scout-testnet.json";
const PASS_PATH = "/opt/flop-cli/.ks-pass";

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const k = argv[i];
    if (k.startsWith("--") && i + 1 < argv.length) {
      out[k.slice(2)] = argv[++i];
    }
  }
  return out;
}

function flopToRawBigInt(valStr) {
  const s = String(valStr).trim();
  if (!/^\d+(?:\.\d+)?$/.test(s)) throw new Error(`bad max-flop: ${s}`);
  const [whole, frac = ""] = s.split(".");
  const padded = (frac + "0".repeat(18)).slice(0, 18);
  return BigInt(whole) * 10n ** 18n + BigInt(padded);
}

function isNonZeroHash(bytes) {
  if (!bytes || typeof bytes.length !== "number" || bytes.length === 0) return false;
  for (let i = 0; i < bytes.length; i++) if (bytes[i] !== 0) return true;
  return false;
}

const args = parseArgs(process.argv.slice(2));
const miner = args.miner;
const model = args.model;
const prompt = args.prompt;
const via = args.via || "auto";
const indexerUrl = args.indexer || process.env.FLOP_INDEXER_URL || "https://mailbox.testnet.flop.network";
const maxTokens = Number(args["max-tokens"] || 220);
const maxDurationSeconds = Number(args["max-duration"] || 1200);
const maxFlop = flopToRawBigInt(args["max-flop"] || "0.05");
const maxFeeMultiplierRaw = args["max-fee-multiplier"] !== undefined
  ? flopToRawBigInt(args["max-fee-multiplier"])
  : undefined;

// Handle relay endpoints (https://chat.flop.network/api/miner-session/<MINER>)
// by keeping endpoint canonical (https://chat.flop.network) for signature paths
// while rewriting /session/* fetch calls to the miner-session relay path.
let endpoint = String(args.endpoint || "").replace(/\/+$/, "");
const relayMatch = endpoint.match(/^(https:\/\/[^/]+)\/api\/miner-session\/([1-9A-HJ-NP-Za-km-z]{45,50})$/);
if (relayMatch) {
  const relayOrigin = relayMatch[1];
  const relayMiner = relayMatch[2];
  endpoint = relayOrigin;
  const realFetch = globalThis.fetch;
  globalThis.fetch = (input, init) => {
    const raw = typeof input === "string" ? input : (input instanceof URL ? input.toString() : input?.url);
    if (typeof raw === "string") {
      try {
        const u = new URL(raw);
        if (u.origin === relayOrigin && !u.search && !u.hash && /^\/session\/[a-z-]+$/.test(u.pathname)) {
          return realFetch(`${relayOrigin}/api/miner-session/${relayMiner}${u.pathname}`, init);
        }
      } catch {}
    }
    return realFetch(input, init);
  };
}

const { Keyring } = await import("/opt/flop-cli/app/node_modules/@polkadot/keyring/index.js");
const { cryptoWaitReady } = await import("/opt/flop-cli/app/node_modules/@polkadot/util-crypto/index.js");
const sdk = await import("/opt/flop-cli/app/node_modules/@flop-labs/sdk/dist/index.js");

await cryptoWaitReady();
const ksJson = JSON.parse(readFileSync(KEYSTORE_PATH, "utf8"));
const pass = readFileSync(PASS_PATH, "utf8").trim();
const pair = new Keyring({ type: "sr25519", ss58Format: 42 }).addFromJson(ksJson);
pair.decodePkcs8(pass);

const tStart = Date.now();
let tAfterOpen = null;
let tAfterTurn = null;
let client = null;

try {
  client = await sdk.FlopClient.createWithKeypair(RPC, pair, { expectedGenesisHash: GENESIS });
  const tConnected = Date.now();

  // Instrument fetch to capture exact open -> turn -> settle timestamps.
  const wrappedFetch = globalThis.fetch;
  globalThis.fetch = async (input, init) => {
    const raw = typeof input === "string" ? input : (input instanceof URL ? input.toString() : input?.url);
    const res = await wrappedFetch(input, init);
    if (typeof raw === "string") {
      if (raw.endsWith("/session/open") && tAfterOpen === null) tAfterOpen = Date.now();
      if (raw.endsWith("/session/turn") && tAfterTurn === null) tAfterTurn = Date.now();
    }
    return res;
  };

  let verifiedAt = null;
  const result = await sdk.runDirectSession({
    api: client.api,
    signer: client.signer,
    miner,
    model,
    prompt,
    maxFlop,
    maxTokens,
    maxDurationSeconds,
    ...(maxFeeMultiplierRaw !== undefined ? { maxFeeMultiplierRaw } : {}),
    via,
    endpoint,
    indexerUrl,
    onVerified: async () => { verifiedAt = Date.now(); },
  });
  const tEnd = Date.now();

  const rcpt = result.receipts?.[0] || {};
  const minerRecv = rcpt.minerRecvMs !== undefined ? Number(rcpt.minerRecvMs) : null;
  const minerDone = rcpt.minerDoneMs !== undefined ? Number(rcpt.minerDoneMs) : null;
  let inferenceMs = rcpt.latencyMs !== undefined ? Number(rcpt.latencyMs) : null;
  if ((inferenceMs === null || inferenceMs <= 0) && minerRecv !== null && minerDone !== null && minerDone >= minerRecv) {
    inferenceMs = minerDone - minerRecv;
  }
  const promptTokens = rcpt.promptTokens !== undefined ? Number(rcpt.promptTokens) : null;
  const completionTokens = rcpt.completionTokens !== undefined ? Number(rcpt.completionTokens) : null;
  const tokPerS = (completionTokens && inferenceMs && inferenceMs > 0)
    ? Number((completionTokens / (inferenceMs / 1000)).toFixed(2))
    : null;
  const gN = rcpt.gN !== undefined ? Number(rcpt.gN) : null;
  const toploc = isNonZeroHash(rcpt.toplocCommitmentHash);
  const leafVersion = rcpt.leafVersion !== undefined ? Number(rcpt.leafVersion) : null;

  const openEnd = tAfterOpen || tConnected;
  const turnEnd = verifiedAt || tAfterTurn || openEnd;
  const openS = Number(((openEnd - tConnected) / 1000).toFixed(1));
  const settleS = Number(((tEnd - turnEnd) / 1000).toFixed(1));
  const wallS = Number(((tEnd - tStart) / 1000).toFixed(1));

  const sett = result.settlement || {};
  const minerPaidFlop = sett.minerPaid !== undefined ? Number(BigInt(sett.minerPaid)) / 1e18 : null;
  const burnedFlop = sett.burned !== undefined ? Number(BigInt(sett.burned)) / 1e18 : null;
  const aggGn = sett.aggregateGn !== undefined ? Number(sett.aggregateGn) : gN;

  console.log(JSON.stringify({
    ok: true,
    reply: result.reply,
    miner: result.miner,
    channel: `0x${Buffer.from(result.channelId).toString("hex")}`,
    settle_tx: result.settleTx || sett.txHash || null,
    cooperative: "cooperative" in sett ? Boolean(sett.cooperative) : null,
    verified_turns: Array.isArray(result.receipts) ? result.receipts.length : 0,
    finish_reason: rcpt.finishReason || null,
    prompt_tokens: promptTokens,
    completion_tokens: completionTokens,
    inference_ms: inferenceMs,
    tok_per_s: tokPerS,
    gn: aggGn,
    toploc,
    leaf_version: leafVersion,
    open_s: openS,
    settle_s: settleS,
    wall_s: wallS,
    miner_paid_flop: minerPaidFlop,
    burned_flop: burnedFlop,
  }));
} catch (error) {
  const channelId = error && typeof error === "object" && "channelId" in error && error.channelId instanceof Uint8Array
    ? `0x${Buffer.from(error.channelId).toString("hex")}`
    : null;
  const diagnostics = sdk.getDirectSessionDiagnostics?.(error);
  console.log(JSON.stringify({
    ok: false,
    code: "SESSION_FAILED",
    message: error instanceof Error ? error.message : String(error),
    channel: channelId,
    ...(diagnostics ? { diagnostics } : {}),
  }));
  process.exitCode = 1;
} finally {
  if (client) {
    try { await client.disconnect(); } catch {}
  }
}
