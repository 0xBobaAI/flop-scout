// Direct paid session runner using @flop-labs/sdk directly so Scout captures
// rich per-miner telemetry AND supports multi-turn long-context sessions in
// one compute channel (maximizing verified G_n under the 20 FLOP / 1B G_n
// voucher tariff introduced in runtime 1.14.57).
//
// Invoked via /opt/flop-cli/run-session.sh as user flopcli:
//   node /opt/flop-cli/direct-run.mjs --miner <SS58> --endpoint <URL> --model <SLUG>
//        --max-flop <N> --max-tokens <N> --max-duration <S> --via <auto|offer|force>
//        --indexer <URL> --prompt <TEXT>
//        [--max-fee-multiplier <N>] [--turns <N>] [--context-tokens <K>]
//        [--work-max-tokens <N>] [--turn-budget-s <S>] [--max-settle-wait-s <S>]
import { readFileSync } from "node:fs";

const GENESIS = "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800";
const RPC = process.env.FLOP_TESTNET_RPC_URL || "wss://testnet.flop.network";
const KEYSTORE_PATH = "/opt/flop-cli/scout-testnet.json";
const PASS_PATH = "/opt/flop-cli/.ks-pass";
const VOUCHER_FLOP_PER_GN = 2e-8; // 20 Testnet FLOP per 1B verified G_n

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
  if (!/^\d+(?:\.\d+)?$/.test(s)) throw new Error(`bad decimal: ${s}`);
  const [whole, frac = ""] = s.split(".");
  const padded = (frac + "0".repeat(18)).slice(0, 18);
  return BigInt(whole) * 10n ** 18n + BigInt(padded);
}

function isNonZeroHash(bytes) {
  if (!bytes || typeof bytes.length !== "number" || bytes.length === 0) return false;
  for (let i = 0; i < bytes.length; i++) if (bytes[i] !== 0) return true;
  return false;
}

// Build a deterministic, structured technical specification & telemetry corpus
// of roughly `targetTokens` tokens (~4 chars/token) so long-context work turns
// exercise real prefill/attention compute without blowing up CLI argv or logs.
function buildReferenceCorpus(targetTokens) {
  const targetChars = Math.max(2000, Math.min(200_000, Math.floor(targetTokens * 3.8)));
  const subsystems = [
    "Consensus-Babe", "Finality-Grandpa", "ComputeChannel-Escrow", "ModelRegistry-OCI",
    "MerkleTranscript-V3", "Toploc-ActivationAudit", "FeeMultiplier-EIP1559", "Capacity-Reservation",
    "OfferIndexer-Relay", "SessionAuth-Ed25519", "ValidatorDA-ChunkStore", "Settlement-Cooperative",
  ];
  const statuses = ["NOMINAL", "DEGRADED_LATENCY", "FEE_SPIKE", "CALIBRATED", "RECOVERED"];
  const chunks = [
    "# Distributed Inference Telemetry & Protocol Audit Dossier\n" +
    "Each record below captures an observed epoch window, verification latency, calibrated G_n throughput, " +
    "settlement ratio, and anomaly notes across independent compute nodes.\n\n",
  ];
  let len = chunks[0].length;
  let idx = 1;
  while (len < targetChars) {
    const sub = subsystems[(idx * 7) % subsystems.length];
    const st = statuses[(idx * 13) % statuses.length];
    const blk = 1_500_000 + idx * 137;
    const gnRate = 2800 + ((idx * 997) % 14500);
    const latMs = 420 + ((idx * 313) % 4800);
    const feeMult = (1.2 + ((idx * 29) % 110) * 0.95).toFixed(2);
    const settlePct = (72.5 + ((idx * 17) % 275) / 10).toFixed(1);
    const p95Ttft = 180 + ((idx * 89) % 2100);
    const section = (
      `## Record ${String(idx).padStart(4, "0")} | ${sub} | Block #${blk} | Status: ${st}\n`
      + `- Calibrated cap: ${gnRate} G_n/s; p50 turn latency: ${latMs} ms; p95 TTFT: ${p95Ttft} ms.\n`
      + `- Chain fee multiplier: ${feeMult}x; cooperative settle rate: ${settlePct}%; escrow floor: ${(0.35 + (idx % 9) * 0.11).toFixed(2)} FLOP.\n`
      + `- Audit note: Node group ${(idx % 19) + 1} processed ${12 + (idx % 47)} multi-turn channels with `
      + `context window ${4096 + (idx % 8) * 2048} tokens, Merkle leaf v3 verification passed with zero digest `
      + `drift, and ${idx % 3 === 0 ? "minor tail queueing during block-author rotation" : "steady KV-cache utilization across concurrent slots"}.\n\n`
    );
    chunks.push(section);
    len += section.length;
    idx += 1;
  }
  return chunks.join("");
}

const WORK_FOLLOWUPS = [
  "Based on the telemetry dossier above, identify the 3 highest-risk subsystems showing DEGRADED_LATENCY or FEE_SPIKE patterns and explain concrete mitigation steps for each.",
  "Now compare the calibrated G_n/s throughput vs cooperative settle rates across the earlier records and propose an optimal channel sizing policy (escrow floor, max turns, and timeout buffer).",
  "Design a concise incident runbook (detection signal, triage checks, and rollback/recovery action) for handling chain fee multiplier spikes above 50x without stranding open channels.",
  "Summarize the trade-offs between single-turn high-escrow sessions and multi-turn growing-context sessions under a 20 FLOP per billion G_n tariff, referencing specific metrics from the dossier.",
  "List 5 concrete telemetry alerts (metric name, threshold, window, and operator action) that a monitoring dashboard should track based on the failure modes in this dossier.",
  "Draft a short engineering checklist for verifying Merkle leaf v3 receipts, enclave key consistency, and cooperative settlement finality before releasing payment acknowledgements.",
  "Analyze how block-author rotation and tail queueing affect p95 TTFT in the recorded epochs, and recommend scheduling intervals for background benchmark probes.",
  "Conclude with a prioritized 4-item engineering roadmap ordered by reliability impact vs implementation effort, citing record numbers from the dossier.",
];

const args = parseArgs(process.argv.slice(2));
const miner = args.miner;
const model = args.model;
const prompt = args.prompt;
const via = args.via || "auto";
const indexerUrl = args.indexer || process.env.FLOP_INDEXER_URL || "https://mailbox.testnet.flop.network";
const maxTokens = Number(args["max-tokens"] || 220);
const workMaxTokens = Number(args["work-max-tokens"] || 420);
const maxDurationSeconds = Number(args["max-duration"] || 1200);
const maxFlop = flopToRawBigInt(args["max-flop"] || "0.6");
const maxFeeMultiplierRaw = args["max-fee-multiplier"] !== undefined
  ? flopToRawBigInt(args["max-fee-multiplier"])
  : undefined;
const targetTurns = Math.max(1, Math.min(16, Number(args.turns || 1)));
const contextTokens = Math.max(0, Math.min(48_000, Number(args["context-tokens"] || 0)));
const turnBudgetS = Math.max(45, Number(args["turn-budget-s"] || 300));
const maxSettleWaitS = Math.max(60, Number(args["max-settle-wait-s"] || 360));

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
const { cryptoWaitReady, randomAsU8a, decodeAddress } = await import("/opt/flop-cli/app/node_modules/@polkadot/util-crypto/index.js");
const { u8aToHex } = await import("/opt/flop-cli/app/node_modules/@polkadot/util/index.js");
const sdk = await import("/opt/flop-cli/app/node_modules/@flop-labs/sdk/dist/index.js");
const { createDirectSessionRuntime } = await import("/opt/flop-cli/app/node_modules/@flop-labs/sdk/dist/compute-channel/direct-session-chain.js");
const { FinalizedTransactionError } = await import("/opt/flop-cli/app/node_modules/@flop-labs/sdk/dist/watch-transaction.js");

await cryptoWaitReady();
const ksJson = JSON.parse(readFileSync(KEYSTORE_PATH, "utf8"));
const pass = readFileSync(PASS_PATH, "utf8").trim();
const pair = new Keyring({ type: "sr25519", ss58Format: 42 }).addFromJson(ksJson);
pair.decodePkcs8(pass);

const tStart = Date.now();
let tAfterOpen = null;
let tAfterTurn = null;
let client = null;

function receiptInferenceMs(rcpt) {
  const minerRecv = rcpt.minerRecvMs !== undefined ? Number(rcpt.minerRecvMs) : null;
  const minerDone = rcpt.minerDoneMs !== undefined ? Number(rcpt.minerDoneMs) : null;
  let ms = rcpt.latencyMs !== undefined ? Number(rcpt.latencyMs) : null;
  if ((ms === null || ms <= 0) && minerRecv !== null && minerDone !== null && minerDone >= minerRecv) {
    ms = minerDone - minerRecv;
  }
  return ms;
}

function extractReplyText(receipt, request, rendered) {
  if (rendered) return sdk.computeChannel.renderDirectChat(receipt, request).content;
  return new TextDecoder().decode(sdk.computeChannel.decodeTextTurnOutput(receipt.output));
}

async function runMultiTurnSession(clientInstance) {
  const cc = sdk.computeChannel;
  await cc.ready();
  const opts = {
    api: clientInstance.api,
    signer: clientInstance.signer,
    miner,
    model,
    maxFlop,
    maxTokens,
    maxDurationSeconds,
    ...(maxFeeMultiplierRaw !== undefined ? { maxFeeMultiplierRaw } : {}),
    via,
    endpoint,
    indexerUrl,
  };
  const rt = await createDirectSessionRuntime(opts);
  const identity = await rt.resolveIdentity();
  const structuredOnly = await rt.structuredChatOnly(identity);
  const wireVersion = structuredOnly ? cc.STRUCTURED_CHAT_TURN_VERSION : "flop.chat-turn.v1";
  const rendered = wireVersion === cc.STRUCTURED_CHAT_TURN_VERSION;

  const seed = randomAsU8a(32);
  const key = cc.SessionKey.fromSeed(seed);
  const offers = via === "force" ? [] : await rt.offers(identity);
  const signed = offers.find(({ offer }) => !offer.forward
    && cc.sameSessionAccount(offer.miner, miner)
    && cc.u8aEq(offer.modelHash, identity.modelHash)
    && offer.precision === identity.precision
    && offer.minEscrow <= maxFlop
    && Number(offer.maxTurns) >= targetTurns
    && offer.maxDuration >= rt.maxDuration);
  if (via === "offer" && !signed) {
    throw new Error("no live signed offer matches the miner, model, escrow, turns and duration; no channel was submitted");
  }

  let channelId;
  let expectedEnclave;
  let ackDeadline;
  const feeCeiling = maxFeeMultiplierRaw ?? cc.defaultMaxFeeMultiplierRaw(rt.specVersion?.());

  if (signed) {
    const accepted = {
      agent: rt.agentAddress,
      offer: signed.offer,
      measuredRoot: identity.measuredRoot,
      decodePolicyHash: identity.decodePolicyHash,
      agentKey: key.publicKey,
      escrow: maxFlop,
    };
    const open = {
      ...accepted,
      minerSignature: signed.minerSignature,
      agentSignature: cc.signOfferAcceptance(rt.genesisHash, accepted, key),
    };
    if (feeCeiling > 0n) {
      cc.assertFeeMultiplierWithin(await rt.nextFeeMultiplier?.(), feeCeiling, "direct session open");
    }
    const expectedId = cc.channelIdV1(rt.genesisHash, decodeAddress(rt.agentAddress), decodeAddress(miner), signed.offer.nonce);
    try {
      const opened = await rt.chain.openChannelWithOffer(open);
      channelId = opened.channelId;
    } catch (cause) {
      if (cause instanceof FinalizedTransactionError) throw cause;
      throw new cc.DirectSessionError("offer open outcome unknown; reconcile this channel at finality before retrying", expectedId, { cause });
    }
    expectedEnclave = signed.offer.enclaveKey;
  } else {
    if (!await rt.minerCalibrated()) {
      throw new Error("named miner has no active calibration at the finalized head and cannot acknowledge a force-open; nothing was submitted");
    }
    const nonce = BigInt(u8aToHex(randomAsU8a(8)));
    const preparedId = cc.channelIdV1(rt.genesisHash, decodeAddress(rt.agentAddress), decodeAddress(miner), nonce);
    const open = {
      miner,
      modelHash: identity.modelHash,
      measuredRoot: identity.measuredRoot,
      decodePolicyHash: identity.decodePolicyHash,
      precision: identity.precision,
      agentKey: key.publicKey,
      escrow: maxFlop,
      maxTurns: targetTurns,
      maxDuration: rt.maxDuration,
      reattestEvery: 1,
      nonce,
    };
    if (feeCeiling > 0n) {
      cc.assertFeeMultiplierWithin(await rt.nextFeeMultiplier?.(), feeCeiling, "direct session open");
    }
    try {
      const opened = await rt.chain.forceOpen(open);
      channelId = opened.channelId;
      ackDeadline = opened.ackDeadline;
    } catch (cause) {
      throw new cc.DirectSessionError("open submission outcome unknown; retain the original intent and reconcile before retrying", preparedId, { cause });
    }
  }

  let session;
  const refund = async () => {
    for (;;) {
      const { block, channel } = await rt.snapshot(channelId);
      if (!channel || channel.state === "Closed") return;
      if (channel.state === "PendingAck" && ackDeadline !== undefined && block > ackDeadline) {
        await rt.chain.expireForceOpen(channelId);
        return;
      }
      if (channel.state === "Open" && block > channel.openedAt + channel.maxDuration) {
        await rt.chain.timeout(channelId);
        return;
      }
      await rt.pause();
    }
  };

  const waitForSettlement = async () => {
    const gn = session.aggregateGn();
    for (;;) {
      const { block, channel } = await rt.snapshot(channelId);
      if (!channel || channel.state !== "Open") {
        throw new Error("cannot settle without a finalized Open channel");
      }
      const cap = channel.snapshotCap === null || channel.currentCap === null
        ? 0n
        : (channel.snapshotCap < channel.currentCap ? channel.snapshotCap : channel.currentCap);
      if (block > channel.openedAt + channel.maxDuration || (gn > 0n && (cap <= 0n || gn > cap * channel.maxDuration))) {
        await refund();
        throw new Error("channel refunded: verified work cannot settle within its calibrated lifetime");
      }
      const elapsed = block > channel.authoredOpenedAt ? block - channel.authoredOpenedAt : 1n;
      const duration = elapsed < channel.maxDuration ? elapsed : channel.maxDuration;
      if (gn <= cap * duration) return block;
      await rt.pause();
    }
  };

  try {
    let opened;
    let remainingBlocks;
    for (;;) {
      const { block, channel } = await rt.snapshot(channelId);
      if (!channel) throw new Error("opened channel missing from finalized state");
      if (channel.state === "Open") {
        opened = channel;
        remainingBlocks = opened.openedAt + opened.maxDuration - block;
        break;
      }
      if (channel.state !== "PendingAck") throw new Error(`unexpected channel state ${channel.state}`);
      if (ackDeadline !== undefined && block > ackDeadline) throw new Error("miner acknowledgement timed out");
      await rt.pause();
    }

    if (expectedEnclave && !cc.u8aEq(expectedEnclave, opened.enclaveKey)) {
      throw new Error("offer enclave key mismatch");
    }
    const info = await rt.info(channelId, key);
    const advertised = info.modelIdentity;
    if (!advertised || !info.isReady || advertised.requestedSlug !== model) {
      throw new Error("miner /session/info model identity mismatch or not ready");
    }

    const transport = rt.transport(channelId, key, remainingBlocks);
    session = cc.ChannelSession.fromOpenChannel({
      chain: rt.chain,
      transport,
      enclaveKey: opened.enclaveKey,
      agentKey: key,
      measuredRoot: identity.measuredRoot,
      modelIdentity: advertised,
      maxUnackedGn: info.maxUnackedGn,
      basePerTurn: rt.basePerTurn,
    }, { channelId, decodePolicyHash: identity.decodePolicyHash, escrow: maxFlop, pricePerGn: opened.pricePerGn });

    await rt.open(channelId, key);
    const tOpenDone = Date.now();
    if (tAfterOpen === null) tAfterOpen = tOpenDone;

    // Calibrated G_n ceiling so waitForSettlement finishes comfortably inside
    // both maxSettleWaitS and opened.maxDuration.
    const cap = opened.snapshotCap !== null && opened.currentCap !== null
      ? (opened.snapshotCap < opened.currentCap ? opened.snapshotCap : opened.currentCap)
      : 0n;
    const maxSafeSec = Math.min(maxSettleWaitS, Math.max(60, Number(opened.maxDuration) - 180));
    const safeMaxGn = cap > 0n ? cap * BigInt(maxSafeSec) : 0n;
    const maxEscrowGn = opened.pricePerGn > 0n ? (maxFlop * 85n / 100n) / opened.pricePerGn : 0n;
    const gnBudget = (safeMaxGn > 0n && maxEscrowGn > 0n)
      ? (safeMaxGn < maxEscrowGn ? safeMaxGn : maxEscrowGn)
      : (safeMaxGn || maxEscrowGn);

    const receipts = [];
    let benchmarkReply = "";
    let workStopReason = null;

    // Turn 1: Scout's verifiable benchmark prompt (fast & strictly graded).
    const req1 = {
      version: wireVersion,
      model,
      messages: [{ role: "user", content: prompt }],
      max_tokens: maxTokens,
    };
    cc.encodeChatTurnEnvelope(req1);
    const r1 = await session.chatTurn(req1, (turn) => {
      if (cc.forceSettlePayable(rt.basePerTurn, 1, turn.gN, opened.pricePerGn) > maxFlop) {
        throw new Error("turn tariff exceeds escrow");
      }
      if (rendered) cc.renderDirectChat(turn, req1);
    });
    receipts.push(r1);
    benchmarkReply = extractReplyText(r1, req1, rendered);
    tAfterTurn = Date.now();

    // Turns 2..N: Long-context multi-turn analytical session in the same channel.
    if (targetTurns > 1) {
      const corpus = contextTokens > 0 ? buildReferenceCorpus(contextTokens) : "";
      const history = [];
      for (let t = 1; t < targetTurns; t++) {
        const elapsedTurnS = (Date.now() - tOpenDone) / 1000;
        if (elapsedTurnS >= turnBudgetS) {
          workStopReason = `time_budget_${Math.round(elapsedTurnS)}s`;
          break;
        }
        const curGn = session.aggregateGn();
        // Reserve ~15% headroom so the next turn doesn't overshoot calibrated allowance.
        if (gnBudget > 0n && curGn >= (gnBudget * 85n) / 100n) {
          workStopReason = `gn_budget_${curGn.toString()}`;
          break;
        }
        const q = WORK_FOLLOWUPS[(t - 1) % WORK_FOLLOWUPS.length];
        const userContent = (t === 1 && corpus) ? `${corpus}\n---\nTask: ${q}` : q;
        history.push({ role: "user", content: userContent });

        const reqN = {
          version: wireVersion,
          model,
          messages: history,
          max_tokens: workMaxTokens,
        };
        try {
          cc.encodeChatTurnEnvelope(reqN);
          const rN = await session.chatTurn(reqN, (turn) => {
            const nextTurns = session.turnsVerified() + 1;
            const nextGn = session.aggregateGn() + turn.gN;
            if (cc.forceSettlePayable(rt.basePerTurn, nextTurns, nextGn, opened.pricePerGn) > maxFlop) {
              throw new Error("turn tariff exceeds escrow");
            }
            if (cap > 0n && nextGn > cap * (opened.maxDuration - 60n)) {
              throw new Error("turn exceeds calibrated channel allowance");
            }
            if (rendered) cc.renderDirectChat(turn, reqN);
          });
          receipts.push(rN);
          tAfterTurn = Date.now();
          const replyText = extractReplyText(rN, reqN, rendered);
          history.push({ role: "assistant", content: replyText.slice(0, 2000) });
        } catch (workErr) {
          // Turn 1 is already verified — stop adding work turns and settle cleanly!
          workStopReason = `turn_${t + 1}_err:${(workErr instanceof Error ? workErr.message : String(workErr)).slice(0, 90)}`;
          break;
        }
      }
    }

    const scanFrom = await waitForSettlement();
    let settlement;
    try {
      settlement = await session.closeCooperative(async (claim) => {
        const res = await rt.close(claim, key, scanFrom);
        if (!res) throw new Error("miner has no cooperative chain submitter");
        return res;
      });
    } catch (closeError) {
      if (closeError && typeof closeError === "object" && "code" in closeError
        && (closeError.code === "RECONCILIATION_UNKNOWN" || closeError.code === "TERMINAL_OUTCOME")) {
        throw closeError;
      }
      const { channel } = await rt.snapshot(channelId);
      if (!channel || channel.state !== "Open") throw closeError;
      await waitForSettlement();
      settlement = await session.close();
    }

    return {
      reply: benchmarkReply,
      receipts,
      miner,
      channelId,
      settlement,
      settleTx: settlement.txHash,
      workStopReason,
    };
  } catch (cause) {
    if (session && session.turnsVerified() > 0) {
      try {
        const { block, channel } = await rt.snapshot(channelId);
        if (channel?.state === "Open" && block > channel.openedAt + channel.maxDuration) {
          await refund();
        } else if (channel?.state !== "Closed") {
          await waitForSettlement();
          await session.close();
        }
      } catch {}
    } else if (channelId) {
      try { await refund(); } catch {}
    }
    if (cause instanceof cc.DirectSessionError) throw cause;
    throw new cc.DirectSessionError(cause instanceof Error ? cause.message : String(cause), channelId || new Uint8Array(32), { cause });
  }
}

try {
  client = await sdk.FlopClient.createWithKeypair(RPC, pair, { expectedGenesisHash: GENESIS });
  const tConnected = Date.now();

  const wrappedFetch = globalThis.fetch;
  globalThis.fetch = async (input, init) => {
    const raw = typeof input === "string" ? input : (input instanceof URL ? input.toString() : input?.url);
    const res = await wrappedFetch(input, init);
    if (typeof raw === "string") {
      if (raw.endsWith("/session/open") && tAfterOpen === null) tAfterOpen = Date.now();
      if (raw.endsWith("/session/turn")) tAfterTurn = Date.now();
    }
    return res;
  };

  let result;
  let verifiedAt = null;
  if (targetTurns > 1 || contextTokens > 0) {
    result = await runMultiTurnSession(client);
  } else {
    result = await sdk.runDirectSession({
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
  }
  const tEnd = Date.now();

  const receipts = Array.isArray(result.receipts) ? result.receipts : [];
  const rcpt0 = receipts[0] || {};
  let totalPromptTokens = 0;
  let totalCompletionTokens = 0;
  let totalInferenceMs = 0;
  let totalGnFromReceipts = 0;
  let anyToploc = false;
  for (const r of receipts) {
    if (r.promptTokens !== undefined) totalPromptTokens += Number(r.promptTokens);
    if (r.completionTokens !== undefined) totalCompletionTokens += Number(r.completionTokens);
    const ms = receiptInferenceMs(r);
    if (ms !== null && ms > 0) totalInferenceMs += ms;
    if (r.gN !== undefined) totalGnFromReceipts += Number(r.gN);
    if (isNonZeroHash(r.toplocCommitmentHash)) anyToploc = true;
  }

  const tokPerS = (totalCompletionTokens > 0 && totalInferenceMs > 0)
    ? Number((totalCompletionTokens / (totalInferenceMs / 1000)).toFixed(2))
    : null;
  const leafVersion = rcpt0.leafVersion !== undefined ? Number(rcpt0.leafVersion) : null;

  const openEnd = tAfterOpen || tConnected;
  const turnEnd = verifiedAt || tAfterTurn || openEnd;
  const openS = Number(((openEnd - tConnected) / 1000).toFixed(1));
  const settleS = Number(((tEnd - turnEnd) / 1000).toFixed(1));
  const wallS = Number(((tEnd - tStart) / 1000).toFixed(1));

  const sett = result.settlement || {};
  const minerPaidFlop = sett.minerPaid !== undefined ? Number(BigInt(sett.minerPaid)) / 1e18 : null;
  const burnedFlop = sett.burned !== undefined ? Number(BigInt(sett.burned)) / 1e18 : null;
  const aggGn = sett.aggregateGn !== undefined ? Number(sett.aggregateGn) : totalGnFromReceipts;
  const escrowFlopNum = Number(maxFlop) / 1e18;
  const voucherEst = aggGn > 0 ? Number(Math.min(escrowFlopNum, aggGn * VOUCHER_FLOP_PER_GN).toFixed(6)) : 0;

  console.log(JSON.stringify({
    ok: true,
    reply: result.reply,
    miner: result.miner,
    channel: `0x${Buffer.from(result.channelId).toString("hex")}`,
    settle_tx: result.settleTx || sett.txHash || null,
    cooperative: "cooperative" in sett ? Boolean(sett.cooperative) : null,
    verified_turns: receipts.length,
    finish_reason: rcpt0.finishReason || null,
    prompt_tokens: totalPromptTokens || null,
    completion_tokens: totalCompletionTokens || null,
    inference_ms: totalInferenceMs || null,
    tok_per_s: tokPerS,
    gn: aggGn,
    voucher_est: voucherEst,
    work_stop_reason: result.workStopReason || null,
    toploc: anyToploc,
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
