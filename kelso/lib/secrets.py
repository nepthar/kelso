import re
import secrets
import string

_ALPHABETS = {
  "alnum": string.ascii_letters + string.digits,
  "password": string.ascii_letters + string.digits + string.punctuation,
  "hex": string.digits + "abcdef",
}


class SecretGenerationError(ValueError):
  pass


def generate_secret(pattern: str) -> str:
  effective = "{alnum:32}" if pattern == "auto" else pattern
  result = re.sub(r"\{([^}]*)\}", _expand_directive, effective)
  if result == pattern:
    raise SecretGenerationError(
      "Pattern did not result in a unique secret - Did you put a literal secret in?"
    )
  return result


def _expand_directive(match: re.Match[str]) -> str:
  keyword, _, arg = match[1].strip().partition(":")
  if keyword not in _ALPHABETS:
    raise SecretGenerationError(f"Unknown directive: {keyword}")
  alphabet = _ALPHABETS[keyword]
  length = int(arg) if arg else 16
  return "".join(secrets.choice(alphabet) for _ in range(length))
