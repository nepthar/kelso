import os
import sys

import db

url = os.environ["GW_ADMIN_URL"].rstrip("/")
if not url.startswith("https://"):
  print(
    f"kelso-gw's admin page needs HTTPS, but its route is {url}. "
    "Remove kelso-gw from any .local HTTP gateway provider (`kelso config kelso-gw route.main=none`).",
    file=sys.stderr,
  )
  raise SystemExit(1)

db.connect()
print(f"{url}/admin/enter?token={db.new_admin_link()}")
