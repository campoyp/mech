"""
scripts/claim_winnings.py — Reclama bonds + ganancias de Reality.eth.

Uso:
    cd /root/omen-resolver
    python3 scripts/claim_winnings.py          # solo muestra estado
    python3 scripts/claim_winnings.py --claim  # envía txs reales

Cómo funciona Reality.eth:
- Cuando respondemos, dejamos un bond en xDAI
- Si nadie disputa en el periodo de finalización → la respuesta se finaliza
- Quien respondió correctamente reclama: su bond + los bonds de quienes se equivocaron
- claimWinnings() necesita reconstruir el historial de respuestas (history_hashes)
"""

import sys, os, json, time, argparse
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv()

from web3 import Web3

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

REALITY_ETH  = "0x79e32aE03fb27B07C89c0c568F80287C01ca2E57"
TRACKER_FILE = Path("answered_markets.json")

ANSWER_YES = "0x0000000000000000000000000000000000000000000000000000000000000001"
ANSWER_NO  = "0x0000000000000000000000000000000000000000000000000000000000000000"

REALITY_ETH_ABI = [
    {
        "inputs": [{"name": "question_id", "type": "bytes32"}],
        "name": "getFinalAnswer",
        "outputs": [{"name": "", "type": "bytes32"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "question_id", "type": "bytes32"}],
        "name": "getFinalizeTS",
        "outputs": [{"name": "", "type": "uint32"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "question_id", "type": "bytes32"}],
        "name": "getBond",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "question_id", "type": "bytes32"}],
        "name": "isFinalized",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "question_id",    "type": "bytes32"},
            {"name": "history_hashes", "type": "bytes32[]"},
            {"name": "addrs",          "type": "address[]"},
            {"name": "bonds",          "type": "uint256[]"},
            {"name": "answers",        "type": "bytes32[]"},
        ],
        "name": "claimWinnings",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True,  "name": "question_id", "type": "bytes32"},
            {"indexed": True,  "name": "user",        "type": "address"},
            {"indexed": False, "name": "answer",      "type": "bytes32"},
            {"indexed": False, "name": "bond",        "type": "uint256"},
            {"indexed": False, "name": "ts",          "type": "uint256"},
            {"indexed": False, "name": "is_commitment","type": "bool"},
        ],
        "name": "LogNewAnswer",
        "type": "event",
    },
]


# ---------------------------------------------------------------------------
# Reconstrucción del historial de Reality.eth
# ---------------------------------------------------------------------------

def compute_history_hash(prev_hash: bytes, answer: bytes, bond: int, addr: str, is_commitment: bool) -> bytes:
    """
    Replica keccak256(abi.encodePacked(prev_hash, answer, bond, addr, is_commitment))
    que usa Reality.eth internamente para cada respuesta.
    """
    addr_bytes = bytes.fromhex(addr.replace("0x", ""))  # 20 bytes
    packed = (
        prev_hash                          # 32 bytes
        + answer                           # 32 bytes
        + bond.to_bytes(32, "big")         # 32 bytes (uint256)
        + addr_bytes                       # 20 bytes (address sin padding)
        + (b'\x01' if is_commitment else b'\x00')  # 1 byte
    )
    return Web3.keccak(packed)


def fetch_answer_history(w3: Web3, reality, question_id: str) -> list[dict]:
    """
    Busca todos los LogNewAnswer events para este question_id y los devuelve
    en orden cronológico (bloque ascendente).
    """
    q_bytes = bytes.fromhex(question_id.replace("0x", ""))

    # Buscar en los últimos 2M bloques (≈3 años en Gnosis)
    latest = w3.eth.block_number
    from_block = max(0, latest - 2_000_000)

    # topic0 observado on-chain en Reality.eth Gnosis (formato v3)
    log_new_answer_topic = "e47ca4ebbbc2990134d1168821f38c5e177f3d5ee564bffeadeaa351905e6221"
    question_topic = "0x" + question_id.replace("0x", "").zfill(64)

    print(f"  Buscando historial de respuestas (bloques {from_block}–{latest})...")

    logs = []
    chunk = 45_000
    for start in range(from_block, latest + 1, chunk):
        end = min(start + chunk - 1, latest)
        try:
            raw = w3.eth.get_logs({
                "address":   Web3.to_checksum_address(REALITY_ETH),
                "fromBlock": start,
                "toBlock":   end,
            })
            for log in raw:
                if (len(log["topics"]) >= 2
                        and log["topics"][0].hex() == log_new_answer_topic.replace("0x", "")
                        and log["topics"][1].hex() == question_topic.replace("0x", "")):
                    logs.append(log)
        except Exception as e:
            print(f"  Warning en bloque {start}: {e}")

    # Parsear y ordenar por bloque
    entries = []
    for log in sorted(logs, key=lambda l: (l["blockNumber"], l["transactionIndex"])):
        data = bytes.fromhex(log["data"].hex().replace("0x", ""))
        answer = "0x" + data[0:32].hex()
        # Formato v3 (160 bytes): answer | history_hash | bond | ts | is_commitment
        # Formato v2 (128 bytes): answer | bond | ts | is_commitment
        if len(data) >= 160:
            bond      = int.from_bytes(data[64:96], "big")   # word[2], saltando history_hash
            is_commit = (data[128] != 0) if len(data) > 128 else False
        else:
            bond      = int.from_bytes(data[32:64], "big")
            is_commit = data[96] != 0 if len(data) > 96 else False
        user = Web3.to_checksum_address("0x" + log["topics"][2].hex()[-40:])
        entries.append({
            "user":          user,
            "answer":        answer,
            "bond":          bond,
            "is_commitment": is_commit,
            "block":         log["blockNumber"],
        })

    print(f"  Encontradas {len(entries)} respuestas en el historial")
    return entries


def build_claim_args(history: list[dict]) -> tuple:
    """
    Construye los arrays que necesita claimWinnings() a partir del historial cronológico.

    Reality.eth pide los arrays en orden INVERSO (más reciente primero).
    history_hashes[i] = hash del historial ANTES de que se enviara la respuesta i.
    El último elemento (history_hashes[-1]) debe ser bytes32(0).
    """
    if not history:
        raise ValueError("Historial vacío")

    # Calcular hashes progresivos (forward)
    hashes_forward = [b'\x00' * 32]  # hash antes de la 1era respuesta = 0
    for entry in history[:-1]:  # todos menos el último
        prev = hashes_forward[-1]
        new_h = compute_history_hash(
            prev_hash     = prev,
            answer        = bytes.fromhex(entry["answer"].replace("0x", "")),
            bond          = entry["bond"],
            addr          = entry["user"],
            is_commitment = entry["is_commitment"],
        )
        hashes_forward.append(new_h)

    # Revertir todo para claimWinnings (más reciente primero)
    history_rev = list(reversed(history))
    hashes_rev  = list(reversed(hashes_forward))

    history_hashes = ["0x" + h.hex() for h in hashes_rev]
    addrs          = [e["user"]   for e in history_rev]
    bonds          = [e["bond"]   for e in history_rev]
    answers        = [e["answer"] for e in history_rev]

    return history_hashes, addrs, bonds, answers


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--claim", action="store_true", help="Enviar txs reales (sin esto solo muestra estado)")
    args = parser.parse_args()

    rpc_url     = os.getenv("GNOSIS_RPC_URL", "https://gnosis.publicnode.com")
    private_key = os.getenv("OPERATOR_PRIVATE_KEY", "")

    w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 120}))
    if not w3.is_connected():
        print(f"ERROR: no se puede conectar a {rpc_url}")
        sys.exit(1)

    reality = w3.eth.contract(
        address=Web3.to_checksum_address(REALITY_ETH),
        abi=REALITY_ETH_ABI,
    )

    account = None
    if args.claim:
        if not private_key:
            print("ERROR: falta OPERATOR_PRIVATE_KEY en .env para enviar txs")
            sys.exit(1)
        account = w3.eth.account.from_key(private_key)
        print(f"Operador: {account.address}")
        balance = w3.from_wei(w3.eth.get_balance(account.address), "ether")
        print(f"Balance : {balance:.4f} XDAI\n")

    # Cargar mercados respondidos
    if not TRACKER_FILE.exists():
        print("No hay answered_markets.json — no has respondido ningún mercado aún.")
        sys.exit(0)

    tracker = json.loads(TRACKER_FILE.read_text())
    # Solo los que enviamos tx (los UNCERTAIN no tienen tx)
    submitted = {qid: data for qid, data in tracker.items()
                 if data.get("tx") and data.get("answer") in ("YES", "NO")}

    if not submitted:
        print("No hay mercados con respuesta enviada para reclamar.")
        sys.exit(0)

    now = int(time.time())
    claimed_any = False

    for question_id, data in submitted.items():
        print(f"\n{'='*60}")
        q_short = data["question"][:70] + ("..." if len(data["question"]) > 70 else "")
        print(f"Pregunta : {q_short}")
        print(f"Respuesta: {data['answer']}  |  Tx: {data['tx'][:20]}...")

        q_bytes = bytes.fromhex(question_id.replace("0x", ""))

        # Estado de finalización
        try:
            finalize_ts = reality.functions.getFinalizeTS(q_bytes).call()
            is_finalized = finalize_ts > 0 and now > finalize_ts
        except Exception as e:
            print(f"  ERROR consultando estado: {e}")
            continue

        if finalize_ts == 0:
            print(f"  Estado: ⏳ Sin respuesta registrada aún en el contrato")
            continue

        if not is_finalized:
            remaining = finalize_ts - now
            h, m = divmod(remaining // 60, 60)
            print(f"  Estado: ⏳ Finaliza en {h}h {m}m")
            continue

        # Finalizada — verificar que ganamos
        try:
            final_answer = reality.functions.getFinalAnswer(q_bytes).call()
            final_hex = "0x" + final_answer.hex()
        except Exception as e:
            print(f"  ERROR consultando respuesta final: {e}")
            continue

        our_answer_hex = ANSWER_YES if data["answer"] == "YES" else ANSWER_NO
        if final_hex != our_answer_hex:
            print(f"  Estado: ❌ DISPUTA PERDIDA — respuesta final: {'YES' if final_hex == ANSWER_YES else 'NO'}")
            continue

        print(f"  Estado: ✅ FINALIZADA — ganamos! (respuesta: {data['answer']})")

        if data.get("claimed"):
            print(f"  Claim : ✅ Ya reclamado anteriormente")
            continue

        if not args.claim:
            print(f"  Claim : 👉 Corre con --claim para reclamar el bond + ganancias")
            continue

        # --- Reclamar ---
        print(f"  Claim : Obteniendo historial de respuestas...")
        try:
            history = fetch_answer_history(w3, reality, question_id)
            if not history:
                print(f"  ERROR: historial vacío — no se puede reclamar")
                continue

            history_hashes, addrs, bonds, answers = build_claim_args(history)

            print(f"  Enviando claimWinnings ({len(history)} respuesta/s en historial)...")

            tx = reality.functions.claimWinnings(
                q_bytes,
                [bytes.fromhex(h.replace("0x", "")) for h in history_hashes],
                addrs,
                bonds,
                [bytes.fromhex(a.replace("0x", "")) for a in answers],
            ).build_transaction({
                "from":     account.address,
                "gas":      500_000,
                "gasPrice": w3.eth.gas_price,
                "nonce":    w3.eth.get_transaction_count(account.address),
            })

            signed  = account.sign_transaction(tx)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

            if receipt.status == 1:
                print(f"  ✅ Reclamado! https://gnosisscan.io/tx/{tx_hash.hex()}")
                tracker[question_id]["claimed"] = True
                TRACKER_FILE.write_text(json.dumps(tracker, indent=2))
                claimed_any = True
            else:
                print(f"  ❌ Tx revirtió: https://gnosisscan.io/tx/{tx_hash.hex()}")

        except Exception as e:
            print(f"  ERROR en claim: {e}")

        time.sleep(3)  # pausa entre txs

    print(f"\n{'='*60}")
    if args.claim and claimed_any:
        new_balance = w3.from_wei(w3.eth.get_balance(account.address), "ether")
        print(f"Balance final: {new_balance:.4f} XDAI")
    elif not args.claim:
        print("Modo lectura — corre con --claim para enviar txs de reclamación.")


if __name__ == "__main__":
    main()
