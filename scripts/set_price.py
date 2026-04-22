"""
scripts/set_price.py — Cambia el maxDeliveryRate del Mech en Gnosis mainnet.

Uso:
    python3 scripts/set_price.py --price 0.008

Requiere OPERATOR_PRIVATE_KEY en .env
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent.parent / ".env")

from web3 import Web3

MECH_ADDRESS = "0x8c5a1E5fCA1F709Cd2af649D95ffcF44328d11e1"
RPC_URL      = os.getenv("GNOSIS_RPC_URL", "https://gnosis.publicnode.com")

MECH_ABI = [
    {
        "inputs": [],
        "name": "maxDeliveryRate",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "newMaxDeliveryRate", "type": "uint256"}],
        "name": "changeMaxDeliveryRate",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--price", type=float, required=True,
                        help="Nuevo precio en xDAI (ej: 0.008)")
    args = parser.parse_args()

    pk = os.getenv("OPERATOR_PRIVATE_KEY", "")
    if not pk:
        print("❌ OPERATOR_PRIVATE_KEY no configurada en .env")
        sys.exit(1)

    w3 = Web3(Web3.HTTPProvider(RPC_URL))
    if not w3.is_connected():
        print("❌ No se pudo conectar al RPC de Gnosis")
        sys.exit(1)

    account  = w3.eth.account.from_key(pk)
    mech     = w3.eth.contract(address=Web3.to_checksum_address(MECH_ADDRESS), abi=MECH_ABI)

    # Precio actual
    current_wei = mech.functions.maxDeliveryRate().call()
    current_xdai = current_wei / 1e18
    print(f"💰 Precio actual: {current_xdai} xDAI ({current_wei} wei)")

    new_wei = int(args.price * 1e18)
    print(f"🔄 Nuevo precio:  {args.price} xDAI ({new_wei} wei)")

    confirm = input("\n¿Confirmar cambio? (s/n): ").strip().lower()
    if confirm != "s":
        print("Cancelado.")
        sys.exit(0)

    # Construir y enviar tx
    tx = mech.functions.changeMaxDeliveryRate(new_wei).build_transaction({
        "from":     account.address,
        "nonce":    w3.eth.get_transaction_count(account.address),
        "gas":      80_000,
        "gasPrice": w3.eth.gas_price,
    })

    signed = w3.eth.account.sign_transaction(tx, pk)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    print(f"\n📤 Tx enviada: https://gnosisscan.io/tx/{tx_hash.hex()}")

    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
    if receipt.status == 1:
        new_rate = mech.functions.maxDeliveryRate().call()
        print(f"✅ Precio actualizado a {new_rate/1e18} xDAI")
    else:
        print("❌ La transacción falló")
        sys.exit(1)


if __name__ == "__main__":
    main()
