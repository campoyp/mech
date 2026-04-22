"""
resolver/agent.py — Loop principal del Omen Resolver con modo disputa.

Dos ciclos por iteración:
  1. RESPONDER  → busca preguntas sin respuesta y las responde primero
  2. DISPUTAR   → busca respuestas incorrectas y las disputa (si DISPUTE_MODE=true)

Variables de entorno (.env):
    GNOSIS_RPC_URL         — RPC de Gnosis mainnet
    OPERATOR_PRIVATE_KEY   — clave privada del operador
    BOND_XDAI              — bond para responder primero (default: 0.1)
    MIN_CONFIDENCE         — confianza mínima para responder (default: 0.90)
    POLL_INTERVAL          — segundos entre ciclos (default: 300)
    MAX_MARKETS_PER_CYCLE  — máximo mercados a procesar (default: 5)
    DRY_RUN                — simular sin enviar txs (default: false)

    # Modo disputa
    DISPUTE_MODE           — activar disputas (default: false)
    MAX_DISPUTE_BOND       — bond máximo a disputar en XDAI (default: 0.5)
    MIN_DISPUTE_CONFIDENCE — confianza mínima para disputar (default: 0.95)
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv()

from web3 import Web3

from resolver.contracts import REALITY_ETH, REALITY_ETH_ABI, ANSWER_YES, ANSWER_NO
from resolver.omen import fetch_open_markets, fetch_answered_markets
from resolver.researcher import research_question

# ---------------------------------------------------------------------------
# Helpers para reclamo de ganancias
# ---------------------------------------------------------------------------

def _compute_history_hash(prev_hash: bytes, answer: bytes, bond: int,
                           addr: str, is_commitment: bool) -> bytes:
    addr_bytes = bytes.fromhex(addr.replace("0x", ""))
    packed = (
        prev_hash
        + answer
        + bond.to_bytes(32, "big")
        + addr_bytes
        + (b'\x01' if is_commitment else b'\x00')
    )
    return Web3.keccak(packed)


def _parse_lna_log(log) -> Optional[dict]:
    """
    Parsea un log de LogNewAnswer (compatible con Reality.eth v2 y v3).
    v2 data: answer(32), bond(32), ts(32), is_commitment(32)
    v3 data: answer(32), history_hash(32), bond(32), ts(32), is_commitment(32)
    topics[1]=question_id, topics[2]=user
    """
    try:
        data = bytes.fromhex(log["data"].hex().replace("0x", ""))
        # Detectar versión por longitud de data
        # v2: 4 words = 128 bytes  |  v3: 5 words = 160 bytes
        if len(data) >= 160:
            answer    = "0x" + data[0:32].hex()
            # data[32:64] = history_hash (ignorar)
            bond      = int.from_bytes(data[64:96], "big")
            is_commit = (data[128] != 0) if len(data) > 128 else False
        else:
            answer    = "0x" + data[0:32].hex()
            bond      = int.from_bytes(data[32:64], "big")
            is_commit = (data[96] != 0) if len(data) > 96 else False
        user = Web3.to_checksum_address("0x" + log["topics"][2].hex()[-40:])
        return {"user": user, "answer": answer, "bond": bond, "is_commitment": is_commit}
    except Exception as e:
        logger.debug("parse_lna_log error: %s", e)
        return None


def _fetch_answer_history(w3: Web3, question_id: str, tx_hash: str = None) -> list[dict]:
    """
    Obtiene el historial de respuestas de LogNewAnswer.

    Estrategia (de más rápida a más lenta):
    1. Si tenemos tx_hash → leer el receipt directamente (instantáneo, sin scanning)
    2. Fallback: scan por bloques con filtro de topics (10 llamadas RPC)
    """
    q_raw = question_id.replace("0x", "").zfill(64).lower()

    # ── PRIMARIO: receipt de nuestra tx ────────────────────────────────────
    # El receipt tiene exactamente los logs de esa tx — no necesitamos filtrar
    # por dirección (puede ser cualquier versión de Reality.eth)
    entries = []
    if tx_hash and not tx_hash.startswith("0xdryrun"):
        try:
            receipt = w3.eth.get_transaction_receipt(tx_hash)
            for log in receipt.logs:
                # Solo verificar que topics[1] == question_id
                if len(log.topics) >= 3 and log.topics[1].hex() == q_raw:
                    parsed = _parse_lna_log(log)
                    if parsed:
                        entries.append(parsed)
            if entries:
                logger.info("   Historial del receipt: %d respuesta/s", len(entries))
                return entries
        except Exception as e:
            logger.debug("receipt lookup: %s", e)

    # ── FALLBACK: scan con filtro de topics ────────────────────────────────
    # Probar ambas firmas (v2 y v3)
    sigs = [
        "LogNewAnswer(bytes32,address,bytes32,uint256,uint256,bool)",      # v2
        "LogNewAnswer(bytes32,bytes32,bytes32,address,uint256,uint256,bool)",  # v3
    ]
    q_topic = "0x" + q_raw
    latest     = w3.eth.block_number - 10
    from_block = max(0, latest - 500_000)
    chunk      = 45_000

    raw_logs = []
    for sig in sigs:
        t0 = "0x" + Web3.keccak(text=sig).hex()
        for start in range(from_block, latest + 1, chunk):
            end = min(start + chunk - 1, latest)
            try:
                batch = w3.eth.get_logs({
                    "address":   Web3.to_checksum_address(REALITY_ETH),
                    "fromBlock": start,
                    "toBlock":   end,
                    "topics":    [t0, q_topic],
                })
                raw_logs.extend(batch)
            except Exception as e:
                logger.warning("fetch_history scan %d-%d: %s", start, end, e)
        if raw_logs:
            break  # encontramos con esta firma

    for log in sorted(raw_logs, key=lambda l: (l["blockNumber"], l["transactionIndex"])):
        parsed = _parse_lna_log(log)
        if parsed:
            entries.append(parsed)

    logger.info("   Historial (scan): %d respuesta/s", len(entries))
    return entries


def _build_claim_args(history: list[dict]) -> tuple:
    """Construye los arrays para claimWinnings() (orden inverso)."""
    hashes_forward = [b'\x00' * 32]
    for entry in history[:-1]:
        hashes_forward.append(_compute_history_hash(
            hashes_forward[-1],
            bytes.fromhex(entry["answer"].replace("0x", "")),
            entry["bond"], entry["user"], entry["is_commitment"],
        ))
    history_rev = list(reversed(history))
    hashes_rev  = list(reversed(hashes_forward))
    return (
        ["0x" + h.hex() for h in hashes_rev],
        [e["user"]   for e in history_rev],
        [e["bond"]   for e in history_rev],
        [e["answer"] for e in history_rev],
    )


def _claim_cycle(w3: Web3, reality, account, tracker: dict, dry_run: bool) -> int:
    """
    Revisa todas las posiciones respondidas y reclama las que finalizaron como ganadoras.
    Retorna el número de claims exitosos.
    """
    now     = int(time.time())
    claimed = 0

    submitted = {qid: d for qid, d in tracker.items()
                 if d.get("tx") and d.get("answer") in ("YES", "NO") and not d.get("claimed")}

    if not submitted:
        return 0

    logger.info("── CICLO 3: RECLAMAR (%d candidatos)", len(submitted))

    for question_id, data in submitted.items():
        q_bytes = bytes.fromhex(question_id.replace("0x", ""))

        try:
            finalize_ts = reality.functions.getFinalizeTS(q_bytes).call()
        except Exception as e:
            logger.debug("getFinalizeTS error %s: %s", question_id[:20], e)
            continue

        if finalize_ts == 0 or now <= finalize_ts:
            continue  # aún no finalizó

        # Verificar que ganamos
        try:
            final_raw = reality.functions.getFinalAnswer(q_bytes).call()
            final_hex = "0x" + final_raw.hex()
        except Exception as e:
            logger.debug("getFinalAnswer error: %s", e)
            continue

        our_hex = ANSWER_YES if data["answer"] == "YES" else ANSWER_NO
        if final_hex != our_hex:
            logger.info("   ❌ Perdida: %s", data["question"][:60])
            tracker[question_id]["claimed"] = True   # no reintentar
            save_tracker(tracker)
            continue

        logger.info("   ✅ Ganada: %s → reclamando bond", data["question"][:60])

        if dry_run:
            logger.info("   [DRY RUN] claim simulado")
            tracker[question_id]["claimed"] = True
            save_tracker(tracker)
            claimed += 1
            continue

        try:
            history = _fetch_answer_history(w3, question_id, tx_hash=data.get("tx"))
            if not history:
                logger.warning("   Historial vacío para %s — skip", question_id[:20])
                continue

            history_hashes, addrs, bonds, answers = _build_claim_args(history)

            tx_built = reality.functions.claimWinnings(
                q_bytes,
                [bytes.fromhex(h.replace("0x", "")) for h in history_hashes],
                addrs,
                bonds,
                [bytes.fromhex(a.replace("0x", "")) for a in answers],
            ).build_transaction({
                "from":     account.address,
                "gas":      300_000,
                "gasPrice": w3.eth.gas_price,
                "nonce":    w3.eth.get_transaction_count(account.address),
            })

            signed  = account.sign_transaction(tx_built)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

            if receipt.status == 1:
                logger.info("   ✓ Reclamado: https://gnosisscan.io/tx/%s", tx_hash.hex())
                tracker[question_id]["claimed"] = True
                save_tracker(tracker)
                claimed += 1
                time.sleep(3)
            else:
                logger.error("   ✗ Claim revirtió: %s", tx_hash.hex())

        except Exception as e:
            logger.error("   Error en claim: %s", e)

    return claimed

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

def _require_env(key: str) -> str:
    val = os.getenv(key)
    if not val:
        logger.critical("Variable de entorno requerida: %s", key)
        sys.exit(1)
    return val


# ---------------------------------------------------------------------------
# Tracker
# ---------------------------------------------------------------------------

TRACKER_FILE = Path("answered_markets.json")

def load_tracker() -> dict:
    if TRACKER_FILE.exists():
        try:
            return json.loads(TRACKER_FILE.read_text())
        except Exception:
            pass
    return {}

def save_tracker(tracker: dict) -> None:
    TRACKER_FILE.write_text(json.dumps(tracker, indent=2))


# ---------------------------------------------------------------------------
# Interacción con Reality.eth
# ---------------------------------------------------------------------------

def submit_answer(
    w3: Web3,
    reality,
    account,
    question_id: str,
    answer: str,
    bond_wei: int,
    max_previous: int = 0,
    dry_run: bool = False,
) -> str | None:
    """
    Envía una respuesta a Reality.eth.
    - Para responder primero: max_previous=0
    - Para disputar: max_previous=bond_actual (protección contra doble disputa)
    """
    q_bytes = bytes.fromhex(question_id.replace("0x", ""))
    a_bytes = bytes.fromhex(answer.replace("0x", ""))

    label  = "YES" if answer == ANSWER_YES else "NO"
    action = "DISPUTA" if max_previous > 0 else "RESPUESTA"
    logger.info("[%s] question=%s answer=%s bond=%.4f XDAI",
                action, question_id[:20] + "...", label,
                w3.from_wei(bond_wei, "ether"))

    if dry_run:
        logger.info("[DRY RUN] tx no enviada")
        return "0xdryrun"

    try:
        tx = reality.functions.submitAnswer(
            q_bytes, a_bytes, max_previous
        ).build_transaction({
            "from":     account.address,
            "value":    bond_wei,
            "gas":      200_000,
            "gasPrice": w3.eth.gas_price,
            "nonce":    w3.eth.get_transaction_count(account.address),
        })
        signed  = account.sign_transaction(tx)
        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

        if receipt.status == 1:
            logger.info("✓ Tx confirmada: https://gnosisscan.io/tx/%s", tx_hash.hex())
            return tx_hash.hex()
        else:
            logger.error("✗ Tx revirtió: %s", tx_hash.hex())
            return None

    except Exception as exc:
        logger.error("Error enviando tx: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Loop principal
# ---------------------------------------------------------------------------

def run() -> None:
    rpc_url     = _require_env("GNOSIS_RPC_URL")
    private_key = _require_env("OPERATOR_PRIVATE_KEY")
    api_key     = _require_env("ANTHROPIC_API_KEY")

    bond_xdai        = float(os.getenv("BOND_XDAI", "0.1"))
    min_conf         = float(os.getenv("MIN_CONFIDENCE", "0.90"))
    poll_interval    = int(os.getenv("POLL_INTERVAL", "300"))
    max_markets      = int(os.getenv("MAX_MARKETS_PER_CYCLE", "5"))
    dry_run          = os.getenv("DRY_RUN", "false").lower() == "true"

    dispute_mode     = os.getenv("DISPUTE_MODE", "false").lower() == "true"
    max_dispute_bond = float(os.getenv("MAX_DISPUTE_BOND", "0.5"))
    min_dispute_conf = float(os.getenv("MIN_DISPUTE_CONFIDENCE", "0.95"))

    w3 = Web3(Web3.HTTPProvider(rpc_url))
    if not w3.is_connected():
        logger.critical("No se puede conectar a: %s", rpc_url)
        sys.exit(1)

    account = w3.eth.account.from_key(private_key)
    reality = w3.eth.contract(
        address=Web3.to_checksum_address(REALITY_ETH),
        abi=REALITY_ETH_ABI,
    )
    bond_wei = w3.to_wei(bond_xdai, "ether")
    tracker  = load_tracker()

    logger.info("=" * 60)
    logger.info("  Omen Resolver — iniciado")
    logger.info("  Operador     : %s", account.address)
    logger.info("  Bond         : %.3f XDAI", bond_xdai)
    logger.info("  Modo disputa : %s (max: %.2f XDAI, min conf: %.0f%%)",
                "ON ✓" if dispute_mode else "OFF", max_dispute_bond, min_dispute_conf * 100)
    logger.info("  DRY RUN      : %s", dry_run)
    logger.info("=" * 60)

    while True:
        balance = float(w3.from_wei(w3.eth.get_balance(account.address), "ether"))
        logger.info("Balance: %.4f XDAI", balance)

        if balance < bond_xdai * 2:
            logger.warning("Balance bajo — esperando recarga")
            time.sleep(poll_interval)
            continue

        answered_this_cycle = 0
        disputed_this_cycle = 0
        claimed_this_cycle  = 0

        # ── CICLO 0: RECLAMAR ganancias finalizadas ──────────────────────────
        try:
            claimed_this_cycle = _claim_cycle(w3, reality, account, tracker, dry_run)
        except Exception as e:
            logger.error("Error en ciclo de reclamos: %s", e)

        # ── CICLO 1: RESPONDER preguntas sin respuesta ───────────────────────
        try:
            markets = fetch_open_markets(w3, reality, max_markets=max_markets * 5)
            pending = [m for m in markets if m.question_id not in tracker]
            logger.info("Mercados nuevos a evaluar: %d", len(pending))

            for market in pending[:max_markets]:
                logger.info("── Evaluando: %s", market.question[:80])

                answer, conf, reasoning = research_question(
                    question=market.question,
                    api_key=api_key,
                    min_confidence=min_conf,
                )

                # Guardar siempre en tracker (incluso uncertain) para no re-evaluar
                entry = {
                    "question": market.question[:80],
                    "answer":   "YES" if answer == ANSWER_YES else ("NO" if answer == ANSWER_NO else "UNCERTAIN"),
                    "conf":     conf,
                    "tx":       None,
                    "ts":       int(time.time()),
                    "claimed":  False,
                    "disputed_by_us": False,
                }

                if answer is None:
                    logger.info("   → UNCERTAIN (%.0f%%) — skip", conf * 100)
                    tracker[market.question_id] = entry
                    save_tracker(tracker)
                    continue

                tx_hash = submit_answer(
                    w3=w3, reality=reality, account=account,
                    question_id=market.question_id,
                    answer=answer,
                    bond_wei=bond_wei,
                    max_previous=0,
                    dry_run=dry_run,
                )

                entry["tx"] = tx_hash
                tracker[market.question_id] = entry
                save_tracker(tracker)

                if tx_hash:
                    answered_this_cycle += 1
                    time.sleep(5)

        except Exception as e:
            logger.error("Error en ciclo de respuestas: %s", e)

        # ── CICLO 2: DISPUTAR respuestas incorrectas ─────────────────────────
        if dispute_mode:
            try:
                disputable = fetch_answered_markets(
                    w3=w3,
                    reality=reality,
                    max_markets=max_markets,
                    max_bond_xdai=max_dispute_bond,
                    lookback_blocks=100_000,
                    already_answered=set(tracker.keys()),
                )
                logger.info("Candidatos a disputar: %d", len(disputable))

                for market in disputable:
                    if balance < max_dispute_bond * 2:
                        logger.warning("Balance insuficiente para disputar — parando")
                        break

                    logger.info("── Analizando disputa: %s", market.question[:80])
                    current_label = "YES" if market.current_answer == ANSWER_YES else "NO"
                    logger.info("   Respuesta actual en cadena: %s | Bond: %.4f XDAI",
                                current_label, w3.from_wei(market.current_bond, "ether"))

                    answer, conf, reasoning = research_question(
                        question=market.question,
                        api_key=api_key,
                        min_confidence=min_dispute_conf,
                    )

                    if answer is None:
                        logger.info("   → Confianza insuficiente (%.0f%%) — no disputar", conf * 100)
                        continue

                    if answer == market.current_answer:
                        logger.info("   → Concordamos con la respuesta actual (%s) — no disputar", current_label)
                        continue

                    # Bond de disputa = doble del actual
                    dispute_bond_wei  = market.current_bond * 2
                    dispute_bond_xdai = float(w3.from_wei(dispute_bond_wei, "ether"))

                    if dispute_bond_xdai > max_dispute_bond:
                        logger.info("   → Bond %.4f XDAI supera máximo %.4f — skip",
                                    dispute_bond_xdai, max_dispute_bond)
                        continue

                    if balance < dispute_bond_xdai + 0.01:
                        logger.warning("   → Balance insuficiente — skip")
                        continue

                    our_label = "YES" if answer == ANSWER_YES else "NO"
                    logger.info("   → DISPUTANDO: %s (confianza %.0f%%)", our_label, conf * 100)
                    logger.info("   Razón: %s", reasoning[:120])

                    tx_hash = submit_answer(
                        w3=w3, reality=reality, account=account,
                        question_id=market.question_id,
                        answer=answer,
                        bond_wei=dispute_bond_wei,
                        max_previous=market.current_bond,
                        dry_run=dry_run,
                    )

                    tracker[market.question_id] = {
                        "question":        market.question[:80],
                        "answer":          our_label,
                        "conf":            conf,
                        "tx":              tx_hash,
                        "ts":              int(time.time()),
                        "claimed":         False,
                        "disputed_by_us":  True,
                        "dispute_bond":    dispute_bond_xdai,
                        "overrode_answer": current_label,
                    }
                    save_tracker(tracker)

                    if tx_hash:
                        disputed_this_cycle += 1
                        balance -= dispute_bond_xdai
                        time.sleep(5)

            except Exception as e:
                logger.error("Error en ciclo de disputas: %s", e)

        logger.info("Ciclo completado — Respondidos: %d | Disputados: %d | Reclamados: %d | Próximo en %ds",
                    answered_this_cycle, disputed_this_cycle, claimed_this_cycle, poll_interval)
        time.sleep(poll_interval)


if __name__ == "__main__":
    run()
