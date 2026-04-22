"""
dashboard/app.py — Panel de monitoreo v2 para agentes Olas en Gnosis.

Novedades v2:
  - Alerta cuando hay bonds listos para reclamar
  - Gráfico de ganancias acumuladas del mech (Chart.js)
  - Win rate de respuestas y disputas por separado
  - Sección "Listos para reclamar" con montos
  - Stat cards ampliadas

Novedades v2.1:
  - Sección Omen Trader — posiciones abiertas, PnL, ROI

Novedades v2.2:
  - Reemplaza Omen Trader por Polymarket Trader (USDC en Polygon)
  - Lee traded_markets.json del polymarket-trader
  - Muestra pill DRY RUN / LIVE, edge, razonamiento de Claude

Arranca en http://0.0.0.0:8079 (o DASHBOARD_PORT)
"""

import json
import os
import subprocess
import time
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template_string
from web3 import Web3

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

BASE_DIR       = Path(__file__).parent.parent
TRACKER_FILE   = BASE_DIR / "answered_markets.json"
POLY_TRACKER   = Path("/root/polymarket-trader/traded_markets.json")
REALITY_ETH    = "0x79e32aE03fb27B07C89c0c568F80287C01ca2E57"
ANSWER_YES     = "0x" + "00" * 31 + "01"
ANSWER_NO      = "0x" + "00" * 32

SERVICES = [
    {"id": "news-sentiment-agent",  "name": "News Sentiment Mech",   "icon": "📡"},
    {"id": "omen-resolver",         "name": "Omen Resolver",          "icon": "🔮"},
    {"id": "polymarket-trader",     "name": "Polymarket Trader",      "icon": "🟣"},
]

REALITY_ABI = [
    {"inputs":[{"name":"question_id","type":"bytes32"}],"name":"getFinalizeTS","outputs":[{"name":"","type":"uint32"}],"stateMutability":"view","type":"function"},
    {"inputs":[{"name":"question_id","type":"bytes32"}],"name":"getFinalAnswer","outputs":[{"name":"","type":"bytes32"}],"stateMutability":"view","type":"function"},
    {"inputs":[{"name":"question_id","type":"bytes32"}],"name":"getBond","outputs":[{"name":"","type":"uint256"}],"stateMutability":"view","type":"function"},
]

MECH_ABI = [
    {"inputs":[],"name":"maxDeliveryRate","outputs":[{"name":"","type":"uint256"}],"stateMutability":"view","type":"function"},
    {"inputs":[],"name":"serviceId","outputs":[{"name":"","type":"uint256"}],"stateMutability":"view","type":"function"},
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True,  "name": "mech",      "type": "address"},
            {"indexed": False, "name": "requestId",  "type": "bytes32"},
            {"indexed": False, "name": "data",       "type": "bytes"},
        ],
        "name": "Request", "type": "event",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True,  "name": "mech",               "type": "address"},
            {"indexed": True,  "name": "mechServiceMultisig", "type": "address"},
            {"indexed": False, "name": "requestId",           "type": "bytes32"},
            {"indexed": False, "name": "deliveryRate",        "type": "uint256"},
            {"indexed": False, "name": "data",                "type": "bytes"},
        ],
        "name": "Deliver", "type": "event",
    },
]

load_dotenv(BASE_DIR / ".env")
app = Flask(__name__)

# ---------------------------------------------------------------------------
# Helpers comunes
# ---------------------------------------------------------------------------

def _w3():
    rpc = os.getenv("GNOSIS_RPC_URL", "https://gnosis.publicnode.com")
    return Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 8}))


def _service_status(sid):
    try:
        r  = subprocess.run(["systemctl", "is-active", sid], capture_output=True, text=True, timeout=5)
        r2 = subprocess.run(["systemctl", "show", sid, "--property=ActiveEnterTimestamp"], capture_output=True, text=True, timeout=5)
        ts_str = r2.stdout.strip().replace("ActiveEnterTimestamp=", "")
        uptime = ""
        if ts_str and ts_str != "n/a":
            try:
                import datetime
                dt    = datetime.datetime.strptime(ts_str, "%a %Y-%m-%d %H:%M:%S %Z").replace(tzinfo=datetime.timezone.utc)
                secs  = int((datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds())
                uptime = f"{secs//3600}h {(secs%3600)//60}m" if secs >= 3600 else f"{secs//60}m {secs%60}s"
            except Exception:
                uptime = ts_str
        return {"active": r.stdout.strip() == "active", "uptime": uptime}
    except Exception:
        return {"active": False, "uptime": ""}


def _recent_logs(sid, lines=40):
    try:
        r = subprocess.run(["journalctl", "-u", sid, f"-n{lines}", "--no-pager", "--output=short"], capture_output=True, text=True, timeout=10)
        return r.stdout.strip().splitlines()
    except Exception:
        return []


def _wallet_balance():
    try:
        pk = os.getenv("OPERATOR_PRIVATE_KEY", "")
        w3 = _w3()
        if not pk or not w3.is_connected():
            return {"address": "—", "balance": "—"}
        acct = w3.eth.account.from_key(pk)
        bal  = w3.from_wei(w3.eth.get_balance(acct.address), "ether")
        return {"address": acct.address, "balance": f"{float(bal):.4f}"}
    except Exception:
        return {"address": "—", "balance": "—"}


def _markets_status():
    if not TRACKER_FILE.exists():
        return []
    try:
        tracker = json.loads(TRACKER_FILE.read_text())
    except Exception:
        return []

    now = int(time.time())
    w3  = _w3()
    reality = None
    if w3.is_connected():
        try:
            reality = w3.eth.contract(address=Web3.to_checksum_address(REALITY_ETH), abi=REALITY_ABI)
        except Exception:
            pass

    markets = []
    for qid, data in tracker.items():
        answer         = data.get("answer", "UNCERTAIN")
        conf           = data.get("conf", 0)
        tx             = data.get("tx")
        claimed        = data.get("claimed", False)
        disputed_by_us = data.get("disputed_by_us", False)
        overrode       = data.get("overrode_answer", "")
        dispute_bond   = data.get("dispute_bond", None)
        ts             = data.get("ts", 0)
        status         = "uncertain"
        finalize_in    = ""
        finalize_ts    = 0
        bond_wei       = 0

        if tx and answer in ("YES", "NO") and reality:
            try:
                q_bytes = bytes.fromhex(qid.replace("0x", ""))
                fts = reality.functions.getFinalizeTS(q_bytes).call()
                finalize_ts = fts
                try:
                    bond_wei = reality.functions.getBond(q_bytes).call()
                except Exception:
                    bond_wei = 0
                if fts == 0:
                    status = "pending_chain"
                elif now < fts:
                    rem = fts - now
                    h, m = divmod(rem // 60, 60)
                    finalize_in = f"{h}h {m}m"
                    status = "pending_finalize"
                else:
                    fhex = "0x" + reality.functions.getFinalAnswer(q_bytes).call().hex()
                    our  = ANSWER_YES if answer == "YES" else ANSWER_NO
                    won  = (fhex == our)
                    status = "claimed" if claimed else ("won" if won else "lost")
            except Exception:
                status = "submitted"
        elif tx and answer in ("YES", "NO"):
            status = "submitted"

        markets.append({
            "question_id":   qid,
            "question":      data.get("question", "")[:80],
            "answer":        answer,
            "confidence":    f"{conf:.0%}" if isinstance(conf, float) else str(conf),
            "conf_raw":      conf if isinstance(conf, float) else 0,
            "tx":            tx,
            "tx_short":      tx[:16] + "..." if tx else None,
            "status":        status,
            "finalize_in":   finalize_in,
            "finalize_ts":   finalize_ts,
            "claimed":       claimed,
            "disputed_by_us": disputed_by_us,
            "overrode":      overrode,
            "dispute_bond":  f"{dispute_bond:.3f}" if dispute_bond else None,
            "dispute_bond_raw": dispute_bond or 0,
            "bond_wei":      bond_wei,
            "ts":            ts,
        })

    order = {"pending_finalize": 0, "pending_chain": 1, "submitted": 2,
              "won": 3, "claimed": 4, "lost": 5, "uncertain": 6}
    markets.sort(key=lambda m: order.get(m["status"], 9))
    return markets


def _claimable_markets(markets):
    """Devuelve markets ganados pero no reclamados."""
    return [m for m in markets if m["status"] == "won" and not m["claimed"]]


# ---------------------------------------------------------------------------
# Mech stats
# ---------------------------------------------------------------------------

def _mech_stats():
    mech_addr_raw = os.getenv("MECH_CONTRACT_ADDRESS", "").strip()
    if not mech_addr_raw:
        return {"error": "MECH_CONTRACT_ADDRESS no configurado en .env"}

    try:
        w3 = _w3()
        if not w3.is_connected():
            return {"error": "RPC desconectado"}

        mech_addr = Web3.to_checksum_address(mech_addr_raw)
        mech      = w3.eth.contract(address=mech_addr, abi=MECH_ABI)

        try:
            max_rate   = mech.functions.maxDeliveryRate().call()
            service_id = mech.functions.serviceId().call()
            price_xdai = float(w3.from_wei(max_rate, "ether"))
        except Exception:
            max_rate = 0; service_id = 0; price_xdai = 0.0

        latest     = w3.eth.block_number
        from_block = max(0, latest - 50_000)

        req_events = []
        del_events = []

        try:
            for log in mech.events.Request().get_logs(fromBlock=from_block, toBlock=latest):
                req_events.append({
                    "requestId": "0x" + log["args"]["requestId"].hex(),
                    "block":     log["blockNumber"],
                    "tx":        "0x" + log["transactionHash"].hex(),
                })
        except Exception:
            pass

        try:
            for log in mech.events.Deliver().get_logs(fromBlock=from_block, toBlock=latest):
                del_events.append({
                    "requestId":          "0x" + log["args"]["requestId"].hex(),
                    "delivery_rate_xdai": float(w3.from_wei(log["args"]["deliveryRate"], "ether")),
                    "block":              log["blockNumber"],
                    "tx":                 "0x" + log["transactionHash"].hex(),
                })
        except Exception:
            pass

        delivered_ids = {d["requestId"] for d in del_events}
        total_earned  = sum(d["delivery_rate_xdai"] for d in del_events)
        pending_count = sum(1 for r in req_events if r["requestId"] not in delivered_ids)

        # Ganancias diarias para el gráfico (agrupar por día aproximado)
        # Gnosis ~5s por bloque → 17,280 bloques/día
        BLOCKS_PER_DAY = 17_280
        daily_earnings = defaultdict(float)
        for d in del_events:
            days_ago = (latest - d["block"]) // BLOCKS_PER_DAY
            day_label = f"-{days_ago}d" if days_ago > 0 else "hoy"
            daily_earnings[days_ago] += d["delivery_rate_xdai"]

        # Construir serie de últimos 7 días
        chart_labels = []
        chart_values = []
        for i in range(6, -1, -1):
            chart_labels.append("hoy" if i == 0 else f"-{i}d")
            chart_values.append(round(daily_earnings.get(i, 0), 6))

        recent = []
        for req in reversed(req_events[-15:]):
            recent.append({
                "requestId_short": req["requestId"][:10] + "...",
                "requestId":       req["requestId"],
                "block":           req["block"],
                "tx":              req["tx"],
                "tx_short":        req["tx"][:16] + "...",
                "delivered":       req["requestId"] in delivered_ids,
                "earned":          next((f'{d["delivery_rate_xdai"]:.4f}' for d in del_events if d["requestId"] == req["requestId"]), "—"),
            })

        return {
            "contract":          mech_addr,
            "service_id":        service_id,
            "price_xdai":        f"{price_xdai:.4f}",
            "blocks_scanned":    50_000,
            "from_block":        from_block,
            "requests_count":    len(req_events),
            "deliveries_count":  len(del_events),
            "pending_count":     pending_count,
            "total_earned_xdai": f"{total_earned:.6f}",
            "chart_labels":      chart_labels,
            "chart_values":      chart_values,
            "recent":            recent,
        }

    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Trader stats
# ---------------------------------------------------------------------------

def _trader_stats():
    if not POLY_TRACKER.exists():
        return {"positions": [], "summary": {"open": 0, "won": 0, "lost": 0,
                "skipped": 0, "open_capital": 0, "total_pnl": 0, "roi": "—",
                "dry_run": True}, "active": False}
    try:
        tracker = json.loads(POLY_TRACKER.read_text())
    except Exception:
        return {"positions": [], "summary": {}, "active": False}

    positions = []
    skipped_count = 0

    for cid, p in tracker.items():
        if p.get("skipped"):
            skipped_count += 1
            continue

        amount  = float(p.get("amount_usdc", 0))
        resolved = p.get("resolved")
        dry_run  = p.get("dry_run", True)

        if resolved is True:
            status = "won"
        elif resolved is False:
            status = "open"
        else:
            status = "open"

        positions.append({
            "question":    p.get("question", "")[:70],
            "outcome":     p.get("outcome", "?"),
            "price":       round(float(p.get("price", 0)), 4),
            "edge":        f"{float(p.get('edge', 0)):.0%}",
            "edge_raw":    float(p.get("edge", 0)),
            "our_prob":    f"{float(p.get('our_prob', 0)):.0%}",
            "market_prob": f"{float(p.get('price', 0)):.0%}",
            "confidence":  f"{float(p.get('confidence', 0)):.0%}",
            "amount_usdc": round(amount, 2),
            "status":      status,
            "order_id":    p.get("order_id", ""),
            "end_date":    p.get("end_date", "")[:10],
            "dry_run":     dry_run,
            "reasoning":   p.get("reasoning", "")[:120],
        })

    open_p   = [p for p in positions if p["status"] == "open"]
    won_p    = [p for p in positions if p["status"] == "won"]
    lost_p   = [p for p in positions if p["status"] == "lost"]
    open_cap = sum(p["amount_usdc"] for p in open_p)
    total_inv = sum(p["amount_usdc"] for p in won_p + lost_p)
    total_pnl = 0  # necesita resolución on-chain para calcularlo
    any_dry   = any(p.get("dry_run") for p in positions) if positions else True

    summary = {
        "open":         len(open_p),
        "won":          len(won_p),
        "lost":         len(lost_p),
        "skipped":      skipped_count,
        "open_capital": round(open_cap, 2),
        "total_pnl":    round(total_pnl, 4),
        "roi":          f"{total_pnl/total_inv:.1%}" if total_inv > 0 else "—",
        "dry_run":      any_dry,
    }

    positions.sort(key=lambda p: 0 if p["status"] == "open" else 1)
    return {"positions": positions, "summary": summary, "active": True}


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@app.route("/api/status")
def api_status():
    services = [{**s, **_service_status(s["id"])} for s in SERVICES]
    markets  = _markets_status()
    submitted = [m for m in markets if m["tx"]]
    claimable = _claimable_markets(markets)

    # Win rates
    resolved  = [m for m in markets if m["status"] in ("won", "claimed", "lost")]
    won_total = [m for m in markets if m["status"] in ("won", "claimed")]
    disputes  = [m for m in markets if m.get("disputed_by_us")]
    disputes_won = [m for m in disputes if m["status"] in ("won", "claimed")]

    win_rate        = f"{len(won_total)/len(resolved):.0%}" if resolved else "—"
    dispute_win_rate = f"{len(disputes_won)/len(disputes):.0%}" if disputes else "—"

    # Suma de bonds reclamables
    claimable_xdai = sum(
        float(w3_from_wei(m["bond_wei"])) for m in claimable
        if m["bond_wei"] > 0
    ) if claimable else 0

    return jsonify({
        "services":  services,
        "wallet":    _wallet_balance(),
        "stats": {
            "total_answered":   len(submitted),
            "won":              len(won_total),
            "claimed":          sum(1 for m in markets if m["status"] == "claimed"),
            "disputed":         len(disputes),
            "uncertain":        sum(1 for m in markets if m["status"] == "uncertain"),
            "claimable_count":  len(claimable),
            "win_rate":         win_rate,
            "dispute_win_rate": dispute_win_rate,
            "pending_finalize": sum(1 for m in markets if m["status"] == "pending_finalize"),
        },
        "claimable":      claimable[:5],  # top 5 para alerta
        "claimable_xdai": f"{claimable_xdai:.4f}",
        "timestamp": int(time.time()),
    })


def w3_from_wei(wei):
    """Helper simple para no necesitar instancia w3."""
    return wei / 1e18


@app.route("/api/markets")
def api_markets():
    return jsonify(_markets_status())


@app.route("/api/mech")
def api_mech():
    return jsonify(_mech_stats())


@app.route("/api/trader")
def api_trader():
    return jsonify(_trader_stats())


@app.route("/api/logs/<service_id>")
def api_logs(service_id):
    if service_id not in {s["id"] for s in SERVICES}:
        return jsonify({"error": "not found"}), 404
    return jsonify({"lines": _recent_logs(service_id)})


# ---------------------------------------------------------------------------
# Frontend v2
# ---------------------------------------------------------------------------

HTML = r"""<!DOCTYPE html>
<html lang="es"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Olas Dashboard v2</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
:root{--bg:#0d1117;--surface:#161b22;--surface2:#21262d;--border:#30363d;--text:#e6edf3;--muted:#8b949e;--green:#3fb950;--red:#f85149;--yellow:#d29922;--blue:#58a6ff;--purple:#bc8cff;--orange:#ffa657;--teal:#39d353}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:'SF Mono','Fira Code',monospace;font-size:13px}
header{background:var(--surface);border-bottom:1px solid var(--border);padding:14px 24px;display:flex;align-items:center;justify-content:space-between}
header h1{font-size:17px;font-weight:600}header h1 span{color:var(--blue)}
.v2badge{background:rgba(88,166,255,.15);color:var(--blue);border:1px solid rgba(88,166,255,.3);border-radius:12px;font-size:10px;padding:2px 8px;margin-left:8px;vertical-align:middle}
#rb{height:2px;background:var(--border)}#rp{height:100%;background:var(--blue);width:100%;transition:width 1s linear}
.container{max-width:1440px;margin:0 auto;padding:20px 24px}

/* Alerta reclamar */
.alert-claim{background:rgba(63,185,80,.08);border:1px solid rgba(63,185,80,.4);border-radius:8px;padding:14px 18px;margin-bottom:20px;display:flex;align-items:center;justify-content:space-between;gap:12px}
.alert-claim.hidden{display:none}
.alert-left{display:flex;align-items:center;gap:12px}
.alert-icon{font-size:22px}
.alert-text strong{color:var(--green);font-size:14px}
.alert-text p{color:var(--muted);font-size:11px;margin-top:2px}
.claim-btn{background:var(--green);color:#000;font-weight:700;border:none;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:12px;font-family:inherit;white-space:nowrap}
.claim-btn:hover{opacity:.85}

/* Stats row - 6 cards */
.stats-row{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin-bottom:20px}
@media(max-width:1100px){.stats-row{grid-template-columns:repeat(3,1fr)}}
.stat-card{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:14px;text-align:center}
.stat-card .value{font-size:26px;font-weight:700}.stat-card .label{color:var(--muted);font-size:10px;margin-top:4px;text-transform:uppercase;letter-spacing:.5px}
.stat-card .sub{color:var(--muted);font-size:10px;margin-top:4px}

.grid-2{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:20px}
.grid-3{display:grid;grid-template-columns:2fr 1fr;gap:16px;margin-bottom:20px}
.mb20{margin-bottom:20px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:8px;overflow:hidden}
.card-header{padding:11px 16px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;background:var(--surface2)}
.card-header h2{font-size:13px;font-weight:600}.card-body{padding:16px}

.svc-list{display:flex;flex-direction:column;gap:10px}
.svc-item{display:flex;align-items:center;justify-content:space-between;background:var(--surface2);border:1px solid var(--border);border-radius:6px;padding:11px 14px}
.svc-left{display:flex;align-items:center;gap:10px}.svc-name{font-weight:600}.svc-up{color:var(--muted);font-size:11px;margin-top:2px}

.pill{padding:3px 10px;border-radius:20px;font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.5px}
.pg{background:rgba(63,185,80,.15);color:var(--green);border:1px solid rgba(63,185,80,.3)}
.pr{background:rgba(248,81,73,.15);color:var(--red);border:1px solid rgba(248,81,73,.3)}
.py{background:rgba(210,153,34,.15);color:var(--yellow);border:1px solid rgba(210,153,34,.3)}
.pb{background:rgba(88,166,255,.15);color:var(--blue);border:1px solid rgba(88,166,255,.3)}
.pp{background:rgba(188,140,255,.15);color:var(--purple);border:1px solid rgba(188,140,255,.3)}
.po{background:rgba(255,166,87,.15);color:var(--orange);border:1px solid rgba(255,166,87,.3)}
.pt{background:rgba(57,211,83,.15);color:var(--teal);border:1px solid rgba(57,211,83,.3)}

.bal-big{font-size:30px;font-weight:700;color:var(--green);text-align:center;padding:10px 0}
.bal-unit{font-size:14px;color:var(--muted)}.addr{font-size:11px;color:var(--muted);word-break:break-all;text-align:center;margin-top:6px}

/* Win rate visual */
.wr-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:4px}
.wr-card{background:var(--surface2);border:1px solid var(--border);border-radius:6px;padding:12px;text-align:center}
.wr-pct{font-size:24px;font-weight:700}.wr-label{color:var(--muted);font-size:10px;margin-top:4px;text-transform:uppercase}
.wr-bar{height:4px;background:var(--border);border-radius:2px;margin-top:8px;overflow:hidden}
.wr-fill{height:100%;border-radius:2px;transition:width .6s ease}

/* Chart */
.chart-wrap{position:relative;height:180px;padding:8px 0}

/* Mech */
.mech-info{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}
.mech-chip{background:var(--surface2);border:1px solid var(--border);border-radius:6px;padding:10px 14px;flex:1;min-width:120px}
.mech-chip .mc-label{color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.5px;margin-bottom:4px}
.mech-chip .mc-value{font-weight:600;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mech-stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:14px}
.ms-card{background:var(--surface2);border:1px solid var(--border);border-radius:6px;padding:12px;text-align:center}
.ms-card .ms-val{font-size:20px;font-weight:700}.ms-card .ms-lbl{color:var(--muted);font-size:10px;margin-top:3px;text-transform:uppercase}

/* Tabla */
.mt{width:100%;border-collapse:collapse}
.mt th{text-align:left;padding:8px 12px;color:var(--muted);font-size:11px;text-transform:uppercase;border-bottom:1px solid var(--border);font-weight:500}
.mt td{padding:9px 12px;border-bottom:1px solid rgba(48,54,61,.6);vertical-align:middle}
.mt tr:last-child td{border-bottom:none}.mt tr:hover td{background:rgba(255,255,255,.02)}
.q-text{max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tx-link{color:var(--blue);text-decoration:none;font-size:11px}.tx-link:hover{text-decoration:underline}
.cb{width:56px;height:4px;background:var(--border);border-radius:2px;display:inline-block;vertical-align:middle;margin-left:6px}
.cf{height:100%;border-radius:2px;background:var(--green)}

/* Claimable list */
.claim-list{display:flex;flex-direction:column;gap:8px}
.claim-item{background:var(--surface2);border:1px solid rgba(63,185,80,.25);border-radius:6px;padding:10px 14px}
.claim-q{font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-bottom:4px}
.claim-meta{display:flex;gap:8px;align-items:center;font-size:11px;color:var(--muted)}

/* Logs */
.log-tabs{display:flex;border-bottom:1px solid var(--border)}
.log-tab{padding:10px 16px;cursor:pointer;font-size:12px;color:var(--muted);border-bottom:2px solid transparent}
.log-tab:hover{color:var(--text)}.log-tab.active{color:var(--blue);border-bottom-color:var(--blue)}
.log-panel{display:none}.log-panel.active{display:block}
.log-box{background:#090d12;padding:12px 16px;font-family:'SF Mono',monospace;font-size:11px;line-height:1.7;max-height:280px;overflow-y:auto;color:#8b949e}
.le{color:var(--red)}.lw{color:var(--yellow)}.lo{color:var(--green)}.li{color:var(--muted)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.dg{background:var(--green);box-shadow:0 0 6px var(--green)}.dr{background:var(--red)}
.yes{color:var(--green);font-weight:700}.no{color:var(--red);font-weight:700}.unc{color:var(--muted)}
.empty{color:var(--muted);text-align:center;padding:20px;font-size:12px}
.err-box{background:rgba(248,81,73,.1);border:1px solid rgba(248,81,73,.3);border-radius:6px;padding:12px;color:var(--red);font-size:12px}
/* Trader */
.trader-stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:14px}
.ts-card{background:var(--surface2);border:1px solid var(--border);border-radius:6px;padding:12px;text-align:center}
.ts-card .ts-val{font-size:20px;font-weight:700}.ts-card .ts-lbl{color:var(--muted);font-size:10px;margin-top:3px;text-transform:uppercase}
.pos-item{background:var(--surface2);border:1px solid var(--border);border-radius:6px;padding:12px 16px;margin-bottom:8px}
.pos-item:last-child{margin-bottom:0}
.pos-top{display:flex;align-items:center;justify-content:space-between;margin-bottom:6px}
.pos-q{font-size:12px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:60%}
.pos-meta{display:flex;gap:8px;align-items:center;font-size:11px;color:var(--muted);flex-wrap:wrap}
.edge-bar{height:3px;background:var(--border);border-radius:2px;margin-top:8px;overflow:hidden}
.edge-fill{height:100%;border-radius:2px;background:var(--teal)}
</style></head><body>
<div id="rb"><div id="rp"></div></div>
<header>
  <h1>🤖 Olas Agent <span>Dashboard</span><span class="v2badge">v2</span></h1>
  <div id="ri" style="color:var(--muted);font-size:11px">Cargando...</div>
</header>
<div class="container">

<!-- Alerta de bonds reclamables -->
<div class="alert-claim hidden" id="alert-claim">
  <div class="alert-left">
    <div class="alert-icon">💰</div>
    <div class="alert-text">
      <strong id="alert-title">Bonds listos para reclamar</strong>
      <p id="alert-sub">Corrí claim_winnings.py para recuperar los fondos</p>
    </div>
  </div>
  <button class="claim-btn" onclick="showClaimCmd()">Ver comando →</button>
</div>

<!-- Stats globales — 6 cards -->
<div class="stats-row">
  <div class="stat-card">
    <div class="value" id="s1">—</div>
    <div class="label">Respondidas</div>
  </div>
  <div class="stat-card">
    <div class="value" style="color:var(--green)" id="s2">—</div>
    <div class="label">Ganadas ✓</div>
    <div class="sub" id="s-wr">win rate —</div>
  </div>
  <div class="stat-card">
    <div class="value" style="color:var(--purple)" id="s5">—</div>
    <div class="label">Disputas ⚔️</div>
    <div class="sub" id="s-dwr">win rate —</div>
  </div>
  <div class="stat-card">
    <div class="value" style="color:var(--blue)" id="s3">—</div>
    <div class="label">Reclamadas 💰</div>
  </div>
  <div class="stat-card">
    <div class="value" style="color:var(--yellow)" id="s-pf">—</div>
    <div class="label">Finalizando ⏳</div>
  </div>
  <div class="stat-card">
    <div class="value" style="color:var(--teal)" id="s-cl">—</div>
    <div class="label">Por reclamar 🔔</div>
  </div>
</div>

<!-- Servicios + Wallet + Win Rates -->
<div class="grid-2 mb20">
  <div class="card">
    <div class="card-header"><h2>⚙️ Servicios</h2></div>
    <div class="card-body"><div class="svc-list" id="svcs"><div class="empty">Cargando...</div></div></div>
  </div>
  <div class="card">
    <div class="card-header"><h2>💰 Wallet Operador</h2></div>
    <div class="card-body">
      <div id="wallet"><div class="empty">Cargando...</div></div>
      <div class="wr-grid" id="wr-grid" style="display:none">
        <div class="wr-card">
          <div class="wr-pct" style="color:var(--green)" id="wr1">—</div>
          <div class="wr-label">Win rate general</div>
          <div class="wr-bar"><div class="wr-fill" style="background:var(--green)" id="wr1b"></div></div>
        </div>
        <div class="wr-card">
          <div class="wr-pct" style="color:var(--purple)" id="wr2">—</div>
          <div class="wr-label">Win rate disputas</div>
          <div class="wr-bar"><div class="wr-fill" style="background:var(--purple)" id="wr2b"></div></div>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- News Sentiment Mech -->
<div class="card mb20">
  <div class="card-header">
    <h2>📡 News Sentiment Mech — Actividad on-chain</h2>
    <span id="mech-scan-note" style="color:var(--muted);font-size:10px"></span>
  </div>
  <div class="card-body" id="mech-body">
    <div class="empty">Cargando actividad on-chain...</div>
  </div>
</div>

<!-- Polymarket Trader -->
<div class="card mb20" id="trader-card">
  <div class="card-header">
    <h2>🟣 Polymarket Trader — Posiciones</h2>
    <div style="display:flex;gap:12px;align-items:center">
      <span id="trader-summary" style="color:var(--muted);font-size:11px"></span>
      <span id="trader-status-pill"></span>
    </div>
  </div>
  <div class="card-body" id="trader-body">
    <div class="empty">Cargando posiciones...</div>
  </div>
</div>

<!-- Omen Resolver: tabla + listos para reclamar -->
<div class="grid-3 mb20">
  <div class="card">
    <div class="card-header">
      <h2>🔮 Omen Resolver — Mercados</h2>
      <span id="mc" style="color:var(--muted);font-size:11px"></span>
    </div>
    <div style="overflow-x:auto">
      <table class="mt" id="mt">
        <thead><tr><th>Pregunta</th><th>Tipo</th><th>Resp.</th><th>Conf.</th><th>Estado</th><th>Tx</th></tr></thead>
        <tbody id="mb"><tr><td colspan="6" class="empty">Cargando...</td></tr></tbody>
      </table>
    </div>
  </div>
  <div class="card">
    <div class="card-header"><h2>🔔 Listos para reclamar</h2></div>
    <div class="card-body" id="claim-panel">
      <div class="empty">Sin mercados finalizados aún</div>
    </div>
  </div>
</div>

<!-- Logs -->
<div class="card mb20">
  <div class="card-header"><h2>📋 Logs en vivo</h2></div>
  <div class="log-tabs" id="lt"></div>
  <div id="lp"></div>
</div>

</div>

<script>
const SVCS=[{"id":"news-sentiment-agent","name":"News Sentiment Mech","icon":"📡"},{"id":"omen-resolver","name":"Omen Resolver","icon":"🔮"},{"id":"polymarket-trader","name":"Polymarket Trader","icon":"🟣"}];
const RS=30;
const esc=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
const col=l=>/ERROR|CRITICAL/i.test(l)?'le':/WARN/i.test(l)?'lw':/[✓✅]|Reclamado|enviada/i.test(l)?'lo':'li';
const SB={uncertain:['py','—'],pending_chain:['py','⏳ En cadena'],submitted:['pb','📤 Enviado'],pending_finalize:['py','⏳ Finalizando'],won:['pg','✅ Ganado'],claimed:['pp','💰 Reclamado'],lost:['pr','❌ Perdido']};

let mechChart=null;

function showClaimCmd(){
  alert('En el VPS, ejecutá:\n\ncd /root/omen-resolver\npython3 scripts/claim_winnings.py --claim\n\nEsto recupera todos los bonds ganados y finalizados.');
}

async function loadStatus(){
  const d=await(await fetch('/api/status')).json();
  document.getElementById('s1').textContent=d.stats.total_answered;
  document.getElementById('s2').textContent=d.stats.won;
  document.getElementById('s3').textContent=d.stats.claimed;
  document.getElementById('s5').textContent=d.stats.disputed;
  document.getElementById('s-pf').textContent=d.stats.pending_finalize||'0';
  document.getElementById('s-cl').textContent=d.stats.claimable_count||'0';
  document.getElementById('s-wr').textContent='win rate '+d.stats.win_rate;
  document.getElementById('s-dwr').textContent='win rate '+d.stats.dispute_win_rate;

  // Win rate bars
  const wr1=d.stats.win_rate,wr2=d.stats.dispute_win_rate;
  document.getElementById('wr1').textContent=wr1;
  document.getElementById('wr2').textContent=wr2;
  const p1=parseInt(wr1)||0,p2=parseInt(wr2)||0;
  document.getElementById('wr1b').style.width=p1+'%';
  document.getElementById('wr2b').style.width=p2+'%';
  if(wr1!=='—'||wr2!=='—') document.getElementById('wr-grid').style.display='grid';

  // Servicios
  document.getElementById('svcs').innerHTML=d.services.map(s=>`
    <div class="svc-item">
      <div class="svc-left"><span style="font-size:18px">${s.icon}</span>
        <div><div class="svc-name">${s.name}</div><div class="svc-up">${s.uptime?'activo hace '+s.uptime:''}</div></div>
      </div>
      <div style="display:flex;align-items:center;gap:8px">
        <span class="dot ${s.active?'dg':'dr'}"></span>
        <span class="pill ${s.active?'pg':'pr'}">${s.active?'ACTIVO':'CAÍDO'}</span>
      </div>
    </div>`).join('');

  // Wallet
  document.getElementById('wallet').innerHTML=`<div class="bal-big">${d.wallet.balance} <span class="bal-unit">XDAI</span></div><div class="addr">${d.wallet.address}</div>`;

  // Alerta reclamar
  const alert=document.getElementById('alert-claim');
  if(d.stats.claimable_count>0){
    alert.classList.remove('hidden');
    document.getElementById('alert-title').textContent=`${d.stats.claimable_count} bond${d.stats.claimable_count>1?'s':''} listo${d.stats.claimable_count>1?'s':''} para reclamar — ${d.claimable_xdai} XDAI disponible`;
    document.getElementById('alert-sub').textContent='Corrí: python3 scripts/claim_winnings.py --claim';
  } else {
    alert.classList.add('hidden');
  }

  // Panel reclamar
  const cp=document.getElementById('claim-panel');
  if(d.claimable&&d.claimable.length>0){
    cp.innerHTML='<div class="claim-list">'+d.claimable.map(m=>`
      <div class="claim-item">
        <div class="claim-q" title="${esc(m.question)}">${esc(m.question)}</div>
        <div class="claim-meta">
          <span class="pill pg" style="font-size:10px">✅ ${m.answer}</span>
          <span>${m.confidence}</span>
          ${m.disputed_by_us?'<span class="pill pp" style="font-size:10px">⚔️ Disputa</span>':''}
        </div>
      </div>`).join('')+'</div><p style="color:var(--muted);font-size:10px;margin-top:10px;text-align:center">claim_winnings.py --claim</p>';
  } else {
    cp.innerHTML='<div class="empty" style="padding:30px 0">Sin bonds finalizados aún<br><span style="font-size:10px;margin-top:6px;display:block">Los bonds finalizan 24-48h después de ser respondidos</span></div>';
  }

  document.getElementById('ri').textContent='Actualizado: '+new Date(d.timestamp*1000).toLocaleTimeString();
}

async function loadMech(){
  const d=await(await fetch('/api/mech')).json();
  const body=document.getElementById('mech-body');
  if(d.error){
    body.innerHTML=`<div class="err-box">⚠️ ${esc(d.error)}</div>`;
    return;
  }
  document.getElementById('mech-scan-note').textContent=`últimos ${(d.blocks_scanned/1000).toFixed(0)}k bloques (~7 días)`;

  body.innerHTML=`
    <div class="mech-info">
      <div class="mech-chip" style="flex:2">
        <div class="mc-label">Contrato mech</div>
        <div class="mc-value"><a class="tx-link" href="https://gnosisscan.io/address/${d.contract}" target="_blank">${d.contract}</a></div>
      </div>
      <div class="mech-chip">
        <div class="mc-label">Service ID (Olas)</div>
        <div class="mc-value"><a class="tx-link" href="https://registry.olas.network/gnosis/services/${d.service_id}" target="_blank">#${d.service_id}</a></div>
      </div>
      <div class="mech-chip">
        <div class="mc-label">Precio por request</div>
        <div class="mc-value" style="color:var(--orange)">${d.price_xdai} XDAI</div>
      </div>
    </div>
    <div class="mech-stats">
      <div class="ms-card"><div class="ms-val" style="color:var(--blue)">${d.requests_count}</div><div class="ms-lbl">Requests</div></div>
      <div class="ms-card"><div class="ms-val" style="color:var(--green)">${d.deliveries_count}</div><div class="ms-lbl">Entregados ✓</div></div>
      <div class="ms-card"><div class="ms-val" style="color:var(--yellow)">${d.pending_count}</div><div class="ms-lbl">Pendientes</div></div>
      <div class="ms-card"><div class="ms-val" style="color:var(--orange)">${d.total_earned_xdai}</div><div class="ms-lbl">XDAI ganado</div></div>
    </div>

    <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px">
      <!-- Gráfico ganancias diarias -->
      <div>
        <div style="color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px">Ganancias diarias (XDAI)</div>
        <div class="chart-wrap"><canvas id="earningsChart"></canvas></div>
      </div>
      <!-- Tabla requests recientes -->
      <div style="overflow-x:auto">
        <div style="color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px">Requests recientes</div>
        <table class="mt">
          <thead><tr><th>Request</th><th>Bloque</th><th>Estado</th><th>XDAI</th></tr></thead>
          <tbody>
            ${d.recent.length===0
              ? '<tr><td colspan="4" class="empty">Sin actividad aún</td></tr>'
              : d.recent.map(r=>`<tr>
                  <td><code style="font-size:11px;color:var(--muted)">${r.requestId_short}</code></td>
                  <td style="color:var(--muted);font-size:11px">${r.block.toLocaleString()}</td>
                  <td>${r.delivered?'<span class="pill pg" style="font-size:10px">✓</span>':'<span class="pill py" style="font-size:10px">⏳</span>'}</td>
                  <td style="color:var(--orange)">${r.delivered?r.earned:'—'}</td>
                </tr>`).join('')
            }
          </tbody>
        </table>
      </div>
    </div>`;

  // Dibujar chart
  const ctx=document.getElementById('earningsChart');
  if(ctx){
    if(mechChart){mechChart.destroy();}
    mechChart=new Chart(ctx,{
      type:'bar',
      data:{
        labels:d.chart_labels,
        datasets:[{
          label:'XDAI',
          data:d.chart_values,
          backgroundColor:'rgba(255,166,87,.25)',
          borderColor:'rgba(255,166,87,.8)',
          borderWidth:1,
          borderRadius:3,
        }]
      },
      options:{
        responsive:true,maintainAspectRatio:false,
        plugins:{legend:{display:false},tooltip:{callbacks:{label:ctx=>`${ctx.parsed.y.toFixed(6)} XDAI`}}},
        scales:{
          x:{grid:{color:'rgba(48,54,61,.5)'},ticks:{color:'#8b949e',font:{size:10}}},
          y:{grid:{color:'rgba(48,54,61,.5)'},ticks:{color:'#8b949e',font:{size:10}},beginAtZero:true}
        }
      }
    });
  }
}

async function loadMarkets(){
  const ms=await(await fetch('/api/markets')).json();
  document.getElementById('mc').textContent=ms.length+' mercados';
  const tb=document.getElementById('mb');
  if(!ms.length){tb.innerHTML='<tr><td colspan="6" class="empty">Sin mercados aún</td></tr>';return;}
  tb.innerHTML=ms.map(m=>{
    const[cls,lbl]=SB[m.status]||['py',m.status];
    const sc=m.finalize_in?`<span class="pill py">⏳ ${m.finalize_in}</span>`:`<span class="pill ${cls}">${lbl}</span>`;
    const ar=m.answer==='YES'?'<span class="yes">YES</span>':m.answer==='NO'?'<span class="no">NO</span>':'<span class="unc">—</span>';
    const tx=m.tx?`<a class="tx-link" href="https://gnosisscan.io/tx/${m.tx}" target="_blank">${m.tx_short}</a>`:'—';
    const cn=parseFloat(m.confidence)||0;
    const tipo=m.disputed_by_us
      ?`<span class="pill pp" title="Disputamos ${m.overrode}, bond ${m.dispute_bond} XDAI">⚔️</span>`
      :m.tx?'<span class="pill pb">1°</span>':'<span class="pill py">—</span>';
    return`<tr>
      <td class="q-text" title="${esc(m.question)}">${esc(m.question)}</td>
      <td>${tipo}</td><td>${ar}</td>
      <td>${m.confidence}<span class="cb"><span class="cf" style="width:${cn*100}%"></span></span></td>
      <td>${sc}</td><td>${tx}</td>
    </tr>`;
  }).join('');
}

async function loadLogs(){
  for(const s of SVCS){
    const d=await(await fetch('/api/logs/'+s.id)).json();
    const p=document.getElementById('lp-'+s.id);if(!p)continue;
    p.innerHTML='<div class="log-box">'+(d.lines.map(l=>`<span class="${col(l)}" style="display:block">${esc(l)}</span>`).join('')||'<span class="li">Sin logs</span>')+'</div>';
    const b=p.querySelector('.log-box');if(b)b.scrollTop=b.scrollHeight;
  }
}

function initTabs(){
  const te=document.getElementById('lt'),pe=document.getElementById('lp');
  SVCS.forEach((s,i)=>{
    const t=document.createElement('div');t.className='log-tab'+(i===0?' active':'');t.textContent=s.icon+' '+s.name;
    t.onclick=()=>{document.querySelectorAll('.log-tab').forEach(x=>x.classList.remove('active'));document.querySelectorAll('.log-panel').forEach(x=>x.classList.remove('active'));t.classList.add('active');document.getElementById('lp-'+s.id).classList.add('active')};
    te.appendChild(t);
    const p=document.createElement('div');p.className='log-panel'+(i===0?' active':'');p.id='lp-'+s.id;p.innerHTML='<div class="log-box"><span class="li">Cargando...</span></div>';
    pe.appendChild(p);
  });
}

function startBar(){const b=document.getElementById('rp');b.style.transition='none';b.style.width='100%';setTimeout(()=>{b.style.transition=`width ${RS}s linear`;b.style.width='0%'},50);}

async function loadTrader(){
  const d=await(await fetch('/api/trader')).json();
  const body=document.getElementById('trader-body');
  const s=d.summary;

  // DRY RUN pill
  const pill=document.getElementById('trader-status-pill');
  pill.innerHTML=s.dry_run?'<span class="pill py">🔸 DRY RUN</span>':'<span class="pill pg">🟢 LIVE</span>';

  // Summary line
  document.getElementById('trader-summary').textContent=
    s.open>0?`${s.open} abierta${s.open>1?'s':''} · $${s.open_capital} USDC en juego · ${s.skipped||0} analizados`
            :`${s.skipped||0} mercados analizados`;

  if(!d.active||!d.positions.length){
    body.innerHTML='<div class="empty">Sin posiciones aún — el trader buscará oportunidades en el próximo ciclo</div>';
    return;
  }

  body.innerHTML=`
    <div class="trader-stats">
      <div class="ts-card"><div class="ts-val" style="color:var(--blue)">${s.open}</div><div class="ts-lbl">Abiertas</div></div>
      <div class="ts-card"><div class="ts-val" style="color:var(--green)">${s.won}</div><div class="ts-lbl">Ganadas ✓</div></div>
      <div class="ts-card"><div class="ts-val" style="color:var(--red)">${s.lost}</div><div class="ts-lbl">Perdidas</div></div>
      <div class="ts-card"><div class="ts-val" style="color:var(--muted)">${s.skipped||0}</div><div class="ts-lbl">Analizados</div></div>
    </div>
    <div id="pos-list">
      ${d.positions.map(p=>{
          const statusMap={open:['pb','🔵 Abierta'],won:['pg','✅ Ganada'],lost:['pr','❌ Perdida']};
          const[sc,sl]=statusMap[p.status]||['py',p.status];
          const outcomeColor=p.outcome==='YES'?'var(--green)':'var(--red)';
          const edgePct=p.edge_raw||0;
          const orderId=p.order_id?p.order_id.toString().slice(0,12)+'...':'—';
          const polyLink=p.order_id&&!p.dry_run
            ?`<a class="tx-link" href="https://polygonscan.com/tx/${p.order_id}" target="_blank">${orderId}</a>`
            :`<span style="color:var(--muted);font-size:11px">${p.dry_run?'[DRY]':orderId}</span>`;
          return`<div class="pos-item">
            <div class="pos-top">
              <div class="pos-q" title="${esc(p.question)}">${esc(p.question)}</div>
              <div style="display:flex;gap:6px;align-items:center">
                <span class="pill ${sc}" style="font-size:10px">${sl}</span>
              </div>
            </div>
            <div class="pos-meta">
              <span style="color:${outcomeColor};font-weight:700">${p.outcome}</span>
              <span>Mercado: ${p.market_prob} → Claude: ${p.our_prob}</span>
              <span style="color:var(--teal)">Edge: ${p.edge}</span>
              <span style="color:var(--orange)">$${p.amount_usdc} USDC</span>
              ${p.end_date?`<span style="color:var(--muted)">exp: ${p.end_date}</span>`:''}
              ${polyLink}
            </div>
            ${p.reasoning?`<div style="color:var(--muted);font-size:10px;margin-top:6px;font-style:italic">${esc(p.reasoning)}</div>`:''}
            <div class="edge-bar"><div class="edge-fill" style="width:${Math.min(edgePct*200,100)}%"></div></div>
          </div>`;
        }).join('')
      }
    </div>`;
}

async function refresh(){
  await Promise.all([loadStatus(),loadMech(),loadMarkets(),loadTrader(),loadLogs()]);
  startBar();
}

initTabs();
refresh();
setInterval(refresh,RS*1000);
</script>
</body></html>"""


@app.route("/")
def index():
    return render_template_string(HTML)


if __name__ == "__main__":
    port = int(os.getenv("DASHBOARD_PORT", "8079"))
    print(f"\n  🚀 Dashboard v2 en http://0.0.0.0:{port}\n")
    app.run(host="0.0.0.0", port=port, debug=False)
