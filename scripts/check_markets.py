import sys, os, time, re
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from dotenv import load_dotenv
load_dotenv()
from resolver.omen import fetch_open_markets
from resolver.researcher import research_question
from resolver.contracts import ANSWER_YES

api_key = os.environ.get("ANTHROPIC_API_KEY")
if not api_key:
    print("ERROR: falta ANTHROPIC_API_KEY en .env")
    sys.exit(1)

print("Buscando mercados abiertos sin respuesta...\n")
markets = fetch_open_markets(max_markets=20)
if not markets:
    print("No hay mercados abiertos sin respuesta ahora.")
    sys.exit(0)

print(f"Encontrados {len(markets)} mercados:\n")
for i, m in enumerate(markets, 1):
    clean_q = re.split(r"\u241f", m.question)[0].strip()
    print(f"[{i}] {clean_q[:100]}")
    print(f"     Abrio: {time.strftime('%Y-%m-%d', time.gmtime(m.opening_timestamp))}")
    answer, conf, reasoning = research_question(question=m.question, api_key=api_key, min_confidence=0.0)
    if answer:
        label = "YES" if answer == ANSWER_YES else "NO"
        print(f"     Claude: {label} (confianza: {conf:.0%})")
    else:
        print(f"     Claude: UNCERTAIN (confianza: {conf:.0%})")
    print(f"     Razon: {reasoning[:120]}")
    print()
    time.sleep(2)