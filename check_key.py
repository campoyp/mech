from dotenv import load_dotenv
import os
load_dotenv()
k = os.getenv('ANTHROPIC_API_KEY', '')
print(f'Longitud: {len(k)}')
print(f'Inicio: {repr(k[:15])}')
print(f'Tiene espacios: {" " in k}')