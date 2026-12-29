import re


def check_page(client, path):
  response = client.get(path)
  assert response.status_code == 200, response.text
  assert response.headers["content-type"].startswith("text/html")
  assert response.headers["cache-control"] == "no-store"
  text = response.text
  ids = re.findall(r'\sid="([^"]+)"', text)
  assert len(ids) == len(set(ids)), path
  for tag in re.findall(r"<script\b[^>]*>", text):
    if "/static/js/" in tag:
      assert 'type="module"' in tag, tag
    assert "src=" in tag or 'type="application/json"' in tag, tag
  for url in re.findall(r'<(?:script|link)\b[^>]*(?:src|href)="([^"]+)"', text):
    assert re.match(r"(/\.kelso)?/(static/|stripes\.css\?)|data:", url), url
  for url in set(re.findall(r'(?:src|href)="((?:/\.kelso)?/static/[^"]+)"', text)):
    assert client.get(url).status_code == 200, url
  return response
