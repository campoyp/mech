"""
resolver/omen.py — Busca preguntas en Reality.eth directamente (sin subgraph).

Dos modos:
  fetch_open_markets()     → preguntas sin respuesta (bond == 0) para responder primero
  fetch_answered_markets() → preguntas ya respondidas pero no finalizadas (para disputar)
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Optional

from web3 import Web3

logger = logging.getLogger(__name__)

REALITY_ETH = "0x79e32aE03fb27B07C89c0c568F80287C01ca2E57"

# Topicos de eventos (keccak256 de la firma)
# LogNewQuestion(bytes32,address,uint256,string,address,uint32,uint32,uint256,uint256)
_TOPIC_NEW_QUESTION = "0x5b91ac14f117a2eb0f3e1f5f5e35f64e7e7c2651c72eb27e82fcee55e9f2ec81"
# LogNewAnswer(bytes32,address,bytes32,uint256,uint256,bool)
_TOPIC_NEW_ANSWER   = "0xe7d85e04e31088523ab51a0b84f5ab3a33f52b82c33741e3c3a0816b9e3b671a"


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------

@dataclass
class OmenMarket:
    question_id: str
    question: str
    opening_timestamp: int
    current_answer: Optional[str]   # bytes32 hex del answer actual, None si no hay
    current_bond: int               # en wei


# ---------------------------------------------------------------------------
# Helpers de decodificación de logs
# ---------------------------------------------------------------------------

def _decode_log_new_question(log) -> Optional[dict]:
    """
    LogNewQuestion:
      indexed:  question_id (bytes32), user (address)
      data:     (uint256 template_id, string question, address arbitrator,
                 uint32 timeout, uint32 opening_ts, uint256 nonce, uint256 created)
    """
    try:
        data = bytes.fromhex(log["data"].hex().replace("0x", ""))
        # Primer campo: template_id (uint256) → 32 bytes
        # Segundo campo: offset de string → 32 bytes
        # Luego viene el string (length + content)
        offset = int.from_bytes(data[32:64], "big")         # offset del string
        str_len = int.from_bytes(data[offset:offset+32], "big")
        question_bytes = data[offset+32: offset+32+str_len]
        question = question_bytes.decode("utf-8", errors="replace")

        # opening_ts está en data[96:128] (template_id, offset, arbitrator, timeout, opening_ts)
        # Estructura real: template_id(32) | string_offset(32) | arbitrator(32) | timeout(32) | opening_ts(32) | ...
        # Nota: address se padea a 32 bytes en ABI encoding
        opening_ts = int.from_bytes(data[128:160], "big")

        question_id = "0x" + log["topics"][1].hex()
        return {"question_id": question_id, "question": question, "opening_ts": opening_ts}
    except Exception as e:
        logger.debug("Error decodificando LogNewQuestion: %s", e)
        return None


def _decode_log_new_answer(log) -> Optional[dict]:
    """
    LogNewAnswer:
      indexed:  question_id (bytes32), user (address)
      data:     (bytes32 answer, uint256 bond, uint256 ts, bool is_commitment)
    """
    try:
        data = bytes.fromhex(log["data"].hex().replace("0x", ""))
        answer = "0x" + data[0:32].hex()
        bond   = int.from_bytes(data[32:64], "big")
        question_id = "0x" + log["topics"][1].hex()
        user        = "0x" + log["topics"][2].hex()[-40:]
        return {"question_id": question_id, "answer": answer, "bond": bond, "user": user,
                "block": log["blockNumber"]}
    except Exception as e:
        logger.debug("Error decodificando LogNewAnswer: %s", e)
        return None


def _get_logs_chunked(w3: Web3, address: str, from_block: int, to_block: int, chunk: int = 5_000) -> list:
    """Itera en chunks para evitar límites del RPC."""
    all_logs = []
    for start in range(from_block, to_block + 1, chunk):
        end = min(start + chunk - 1, to_block)
        try:
            logs = w3.eth.get_logs({"address": address, "fromBlock": start, "toBlock": end})
            all_logs.extend(logs)
        except Exception as e:
            logger.warning("get_logs error en %d-%d: %s", start, end, e)
    return all_logs


# ---------------------------------------------------------------------------
# Fetch mercados SIN respuesta (para responder primero)
# ---------------------------------------------------------------------------

def fetch_open_markets(
    w3: Web3,
    reality,
    max_markets: int = 20,
    lookback_blocks: int = 500_000,
) -> list[OmenMarket]:
    """
    Escanea LogNewQuestion en Reality.eth y devuelve preguntas:
    - opening_ts <= ahora (ya vencidas)
    - bond == 0 en cadena (nadie respondió)
    - no finalizadas
    """
    latest     = w3.eth.block_number
    from_block = max(0, latest - lookback_blocks)
    now        = int(time.time())

    logger.info("Buscando preguntas en Reality.eth (ultimos %d bloques)...", lookback_blocks)

    raw_logs = _get_logs_chunked(w3, REALITY_ETH, from_block, latest)
    logger.info("Logs totales obtenidos: %d", len(raw_logs))

    # Filtrar solo LogNewQuestion
    nq_logs = [l for l in raw_logs if len(l["topics"]) >= 2 and l["topics"][0].hex() == _TOPIC_NEW_QUESTION.replace("0x","")]
    logger.info("LogNewQuestion events: %d", len(nq_logs))

    markets = []
    for log in nq_logs:
        decoded = _decode_log_new_question(log)
        if not decoded:
            continue
        if decoded["opening_ts"] > now:
            continue  # aún no venció

        qid = decoded["question_id"]
        try:
            q_bytes   = bytes.fromhex(qid.replace("0x", ""))
            bond      = reality.functions.getBond(q_bytes).call()
            finalize_ts = reality.functions.getFinalizeTS(q_bytes).call()
        except Exception:
            continue

        if bond > 0:
            continue           # ya tiene respuesta
        if finalize_ts > 0 and now > finalize_ts:
            continue           # ya finalizado

        markets.append(OmenMarket(
            question_id=qid,
            question=decoded["question"],
            opening_timestamp=decoded["opening_ts"],
            current_answer=None,
            current_bond=0,
        ))

    logger.info("Mercados abiertos sin respuesta: %d", len(markets))
    return markets[:max_markets]


# ---------------------------------------------------------------------------
# Fetch mercados CON respuesta (para disputar)
# ---------------------------------------------------------------------------

def fetch_answered_markets(
    w3: Web3,
    reality,
    max_markets: int = 15,
    max_bond_xdai: float = 0.5,
    lookback_blocks: int = 100_000,
    already_answered: set[str] = None,
) -> list[OmenMarket]:
    """
    Escanea LogNewAnswer y devuelve preguntas:
    - Tienen una respuesta actual (bond > 0)
    - Bond <= max_bond_xdai XDAI (no sobre-exponer capital)
    - No finalizadas todavía (dentro de ventana de disputa)
    - No están en nuestro tracker (no las respondimos nosotros)

    Estas son candidatas a disputar si Claude discrepa con la respuesta actual.
    """
    if already_answered is None:
        already_answered = set()

    latest     = w3.eth.block_number
    from_block = max(0, latest - lookback_blocks)
    now        = int(time.time())
    max_bond_wei = w3.to_wei(max_bond_xdai, "ether")

    logger.info("Buscando mercados disputables (ultimos %d bloques, bond <= %.2f XDAI)...",
                lookback_blocks, max_bond_xdai)

    raw_logs = _get_logs_chunked(w3, REALITY_ETH, from_block, latest)
    na_logs  = [l for l in raw_logs if len(l["topics"]) >= 3
                and l["topics"][0].hex() == _TOPIC_NEW_ANSWER.replace("0x","")]

    logger.info("LogNewAnswer events: %d", len(na_logs))

    # Agrupar por question_id → quedarse con la respuesta más reciente
    latest_answer: dict[str, dict] = {}
    for log in sorted(na_logs, key=lambda l: l["blockNumber"]):
        decoded = _decode_log_new_answer(log)
        if decoded:
            latest_answer[decoded["question_id"]] = decoded

    candidates = []
    for qid, answer_data in latest_answer.items():

        # Ignorar si ya la tenemos en el tracker
        if qid in already_answered:
            continue

        # Filtrar por bond máximo
        if answer_data["bond"] > max_bond_wei:
            continue

        try:
            q_bytes     = bytes.fromhex(qid.replace("0x", ""))
            finalize_ts = reality.functions.getFinalizeTS(q_bytes).call()
            current_bond = reality.functions.getBond(q_bytes).call()
        except Exception:
            continue

        # Ignorar si ya finalizó o si el bond cambió (alguien disputó antes que nosotros)
        if finalize_ts > 0 and now > finalize_ts:
            continue
        if current_bond != answer_data["bond"]:
            continue

        # Buscar el texto de la pregunta en LogNewQuestion
        # (usamos el topic de question_id)
        q_topic  = "0x" + qid.replace("0x", "").zfill(64)
        nq_match = _get_logs_chunked(w3, REALITY_ETH, max(0, latest - 500_000), latest, chunk=50_000)
        question_text = ""
        for l in nq_match:
            if (len(l["topics"]) >= 2
                    and l["topics"][0].hex() == _TOPIC_NEW_QUESTION.replace("0x","")
                    and "0x" + l["topics"][1].hex() == qid):
                decoded_q = _decode_log_new_question(l)
                if decoded_q:
                    question_text = decoded_q["question"]
                    break

        if not question_text:
            continue

        candidates.append(OmenMarket(
            question_id=qid,
            question=question_text,
            opening_timestamp=answer_data["block"],  # aprox
            current_answer=answer_data["answer"],
            current_bond=current_bond,
        ))

    logger.info("Candidatos a disputar: %d", len(candidates))
    # Priorizar los de mayor bond (más ganancia potencial)
    candidates.sort(key=lambda m: m.current_bond, reverse=True)
    return candidates[:max_markets]
