"""Make a key for one robot.

    python token-server/new_robot_key.py robot-03

Prints the key for that robot's .env and the entry to add to ROBOT_KEYS in the server's .env.
The key is shown once and not stored anywhere: if it is lost, make a new one.
"""

import sys

from robot_keys import ROBOT_ID, hash_key, new_key

if len(sys.argv) != 2 or not ROBOT_ID.match(sys.argv[1]):
    sys.exit("usage: python new_robot_key.py <robot-id>   (letters, digits, - and _ only)")

robot = sys.argv[1]
key = new_key()
print(f"""
On the robot, in its .env:
  ROBOT_ID={robot}
  ROBOT_KEY={key}

On the server, add this entry to ROBOT_KEYS in .env (comma-separated with the others):
  {robot}:{hash_key(key)}

Then restart the token server: docker compose up -d token-server
""")
