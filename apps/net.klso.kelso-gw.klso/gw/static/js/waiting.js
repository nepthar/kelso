// A domain's first certificate takes minutes: show how it went without a reload by hand.
setTimeout(() => {
  if (!document.querySelector("dialog[open]")) location.reload();
}, 5000);
