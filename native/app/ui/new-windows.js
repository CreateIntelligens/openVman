// 手機沒有新分頁：iPhone 點了沒反應，Android 會把整個 App 換成那一頁。改請外殼用系統瀏覽器開，跟電腦一樣。
{
  const openOutside = (url) => {
    location.href = `openvman-shell:open?url=${encodeURIComponent(new URL(url, location.href))}`;
  };
  const open = window.open.bind(window);
  window.open = (url, target, ...rest) => {
    // 指定在目前視窗開的不是新分頁，照原本的走。
    if (["_self", "_parent", "_top"].includes(target?.toLowerCase())) return open(url, target, ...rest);
    if (url) openOutside(url);
    return null;
  };
  addEventListener("click", (event) => {
    const link = event.target.closest?.('a[target="_blank"][href]');
    if (!link || event.defaultPrevented) return;
    event.preventDefault();
    openOutside(link.href);
  });
}
