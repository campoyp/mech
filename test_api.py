import anthropic
from dotenv import load_dotenv
import os

load_dotenv()
key = os.getenv("ANTHROPIC_API_KEY", "")
print(f"Key cargada: {key[:20]}...")

client = anthropic.Anthropic(api_key=key)

try:
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=50,
        messages=[{"role": "user", "content": "Say hello"}]
    )
    print("ÉXITO:", response.content[0].text)
except Exception as e:
    print(f"ERROR tipo: {type(e).__name__}")
    print(f"ERROR mensaje: {e}")