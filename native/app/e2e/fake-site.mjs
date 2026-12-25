/** 代替正式網站：可以關掉、回錯誤碼、加標頭，用來驗外殼怎麼應付。 */
import { createServer } from "node:http";

const PORT = 38080;
const PAGE = `<title>site</title><meta name="viewport" content="width=device-width"><div id="app"></div>
<script>app.textContent = location.pathname + location.search;
// 測試工具執行的程式會被當成使用者操作，所以出不出得了聲要網頁載入時自己試。
const sound = new AudioContext();
window.soundWithoutTap = Promise.race([sound.resume(), new Promise((resolve) => setTimeout(resolve, 2000))]).then(() => sound.state);
</script>`;
export const SITE = `http://127.0.0.1:${PORT}`;

let server;
export const site = {
  status: 200,
  headers: {},
  async start() {
    server = createServer((_request, response) => {
      response.writeHead(site.status, { "Content-Type": "text/html; charset=utf-8", ...site.headers });
      response.end(site.status === 200 ? PAGE : "<h1>502 Bad Gateway</h1>");
    });
    await new Promise((resolve) => server.listen(PORT, "127.0.0.1", resolve));
  },
  async stop() {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  },
};
