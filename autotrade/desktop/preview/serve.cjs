// 在瀏覽器裡預覽桌面程式的畫面（不用裝 Rust）：`node preview/serve.cjs`，然後開 http://127.0.0.1:4317
// 做的事：把 ui/ 的檔案原封不動送出去，只在 index.html 的 app.js 前面多塞一行載入 mock.js（假的背景）。
// 這個資料夾不會被打包進桌面程式。

const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

const PORT = Number(process.env.PORT || 4317);
const UI = path.join(__dirname, "..", "ui");
const TYPES = { ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8" };

http
  .createServer((request, response) => {
    const name = new URL(request.url, "http://x").pathname.replace(/^\/+/, "") || "index.html";
    const file = name === "__mock.js" ? path.join(__dirname, "mock.js") : path.join(UI, path.basename(name));
    fs.readFile(file, (error, bytes) => {
      if (error) {
        response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
        response.end("沒有這個檔");
        return;
      }
      let body = bytes;
      if (name === "index.html") {
        body = bytes.toString("utf8").replace('<script src="app.js">', '<script src="__mock.js"></script>\n  <script src="app.js">');
      }
      // 跟打包後一樣嚴：不准行內的樣式與程式
      response.writeHead(200, {
        "Content-Type": TYPES[path.extname(file)] || "application/octet-stream",
        "Content-Security-Policy": "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:",
        "Cache-Control": "no-store",
      });
      response.end(body);
    });
  })
  .listen(PORT, "127.0.0.1", () => console.log(`預覽：http://127.0.0.1:${PORT}`));
