// The workflow's own test app: one page that says hello. No dependencies.
const http = require("http");
const port = Number(process.env.PORT || 8080);
http
  .createServer((req, res) => {
    res.writeHead(200, { "content-type": "text/plain; charset=utf-8" });
    res.end("hello\n");
  })
  .listen(port);
