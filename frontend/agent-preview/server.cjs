const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const preview = __dirname;
const port=Number(process.argv[2]||5194);
if(!Number.isInteger(port)||port<1024||port>65535)throw Error("Invalid preview port");
const types = { '.html':'text/html; charset=utf-8', '.css':'text/css; charset=utf-8', '.js':'text/javascript; charset=utf-8', '.json':'application/json; charset=utf-8', '.woff2':'font/woff2', '.txt':'text/plain; charset=utf-8' };
http.createServer((req,res)=>{
  let url;
  try { url = new URL(req.url, 'http://127.0.0.1').pathname; url = decodeURIComponent(url); } catch { res.writeHead(400); res.end(); return; }
  if (url === '/favicon.ico') { res.writeHead(204);res.end();return; }
  if (url === '/' || url === '/agent-preview/') {res.writeHead(302, {Location:'/agent-preview/index.html'});res.end();return;}
  const file = path.resolve(root, '.' + url);
  const allowed = file.startsWith(preview + path.sep) || file === path.join(root,'src/styles/approved-workbench.css');
  if (!allowed || !fs.existsSync(file) || !fs.statSync(file).isFile()) {res.writeHead(404);res.end('Not found');return;}
  res.writeHead(200, {'Content-Type':types[path.extname(file)] || 'application/octet-stream','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'});
  fs.createReadStream(file).pipe(res);
}).listen(port, '127.0.0.1', ()=>console.log('Krim Agent preview ready at 127.0.0.1:'+port));
