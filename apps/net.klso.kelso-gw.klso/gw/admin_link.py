import os

import db

db.connect()
print(
  f"{os.environ['GW_ADMIN_URL'].rstrip('/')}/admin/enter?token={db.new_admin_link()}"
)
