// 每個頁面都會先執行這段。只用網址通知外殼，不碰任何外殼指令。
addEventListener("keydown", (event) => {
  let action = "";
  if (event.key === "F11") action = "fullscreen";
  if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.code === "KeyS") action = "settings";
  if (!action) return;
  event.preventDefault();
  location.href = `openvman-shell:${action}`;
}, true);
