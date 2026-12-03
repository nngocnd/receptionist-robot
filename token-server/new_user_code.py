"""Give a guest an ID code to type on the robot.

    python token-server/new_user_code.py guest-3            # random 8-digit code
    python token-server/new_user_code.py guest-3 12345678   # a code you choose

Adds the code's hash to USER_CODES_FILE (default token-server/user_codes.json). The code itself
is shown once and not stored: if it is lost, make a new one. Under Docker run it in the container:
    docker compose exec token-server python new_user_code.py guest-3
"""

import os
from pathlib import Path
import sys

import user_codes

if len(sys.argv) not in (2, 3):
    sys.exit("usage: python new_user_code.py <user-id> [code]")

user_id = sys.argv[1]
code = user_codes.normalize(sys.argv[2]) if len(sys.argv) == 3 else user_codes.new_code()
path = Path(os.getenv("USER_CODES_FILE") or user_codes.DEFAULT_FILE)
try:
    user_codes.add(path, code, user_id)
except ValueError as e:
    sys.exit(f"not added: {e}")

print(f"""
ID code for {user_id}: {code}
Saved to {path}. The token server picks it up without a restart.
""")
