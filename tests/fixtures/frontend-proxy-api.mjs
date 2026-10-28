import http from 'node:http';
import { createHash } from 'node:crypto';

let writes = 0;
let receivedBytes = 0;
const attachment = Buffer.from('504b03040001020300ff80', 'hex');
http.createServer(async (request, response) => {
  if (request.url === '/ops/api/v1/progress') {
    response.writeHead(200, { 'Content-Type': 'application/json' });
    return response.end(JSON.stringify({ receivedBytes }));
  }
  if (request.url === '/ops/api/v1/download') {
    response.writeHead(200, {
      'Content-Type': 'application/zip',
      'Content-Disposition': 'attachment; filename="files.zip"',
    });
    return response.end(attachment);
  }
  if (request.url === '/ops/api/v1/write-error') {
    writes += 1;
    response.writeHead(503, { 'Content-Type': 'application/json' });
    return response.end(JSON.stringify({ error: { code: 'UPSTREAM_BUSY' }, writes }));
  }
  if (request.url === '/ops/api/v1/missing') {
    response.writeHead(404, { 'Content-Type': 'application/json' });
    return response.end(JSON.stringify({ error: { code: 'NOT_FOUND' } }));
  }
  const hash = createHash('sha256');
  let bytes = 0;
  for await (const chunk of request) {
    hash.update(chunk); bytes += chunk.length;
    if (request.method === 'PUT') receivedBytes = bytes;
  }
  response.writeHead(200, {
    'Content-Type': 'application/json',
    'Set-Cookie': 'ops_session=synthetic-test; HttpOnly; SameSite=Lax; Path=/',
  });
  response.end(JSON.stringify({ method: request.method, url: request.url,
    headers: request.headers, bytes, sha256: hash.digest('hex'), writes }));
}).listen(8000, '0.0.0.0');
