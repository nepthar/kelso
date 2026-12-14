"""Callers that ask the same thing at once share one answer."""

import asyncio


class Shared:
  def __init__(self):
    self._asking: dict[object, asyncio.Task] = {}

  def __contains__(self, key) -> bool:
    return key in self._asking

  def __len__(self) -> int:
    return len(self._asking)

  async def ask(self, key, question):
    task = self._asking.get(key)
    if task is None:
      task = asyncio.ensure_future(question())
      self._asking[key] = task
      task.add_done_callback(lambda done: self._answered(key, done))
    # Shielded: one waiter cancelling must not fail the others.
    return await asyncio.shield(task)

  def _answered(self, key, task: asyncio.Task) -> None:
    if self._asking.get(key) is task:
      del self._asking[key]
    # Else asyncio reports a failure every waiter gave up on as unhandled.
    if not task.cancelled():
      task.exception()

  def forget(self, which) -> None:
    for key in [k for k in self._asking if which(k)]:
      del self._asking[key]
