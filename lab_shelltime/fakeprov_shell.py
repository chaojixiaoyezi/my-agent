"""lead 12-19: loopback fake OpenAI-compatible provider for run_command preparation timing (no LLM).
A business call returns one run_command tool call per round, cycling CMDS, until the conversation holds N tool
results, then a final text. Capability probes are answered as in hfrun/fakeprov_stress.py.
argv: <port file> <log file> <N> <fixed port or 0>"""
import json, re, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port_file, log_file, N, FIXED = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
T = "python3 -c 'import time;print(\"T\",repr(time.time()))'"
CMDS = [T, "cat /etc/hostname", "echo hello", "pwd", "ls", "cat /etc/os-release", "true", "date"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.client_address[0] == '127.0.0.1' and self.path == '/v1/chat/completions'
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        rows = [item['function'] for item in payload.get('tools', [])]
        kind, finish, reply = 'business', 'stop', {'role': 'assistant', 'content': '完成'}
        done = sum(1 for m in payload.get('messages', []) if m.get('role') == 'tool')
        names = {row['name'] for row in rows}
        users = [m for m in payload.get('messages', []) if m.get('role') == 'user']
        seed = any('SEED' in json.dumps(m.get('content'), ensure_ascii=False) for m in users)
        tools_msgs = [m for m in payload.get('messages', []) if m.get('role') == 'tool']
        last_tool = json.dumps(tools_msgs[-1].get('content'), ensure_ascii=False)[:3000] if tools_msgs else ''
        if 'run_command' in names and done < N and not seed:
            kind, finish = 'shell', 'tool_calls'
            args = {'command': CMDS[done % len(CMDS)]}
            reply = {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': 's%d-%d' % (done + 1, int(time.time() * 1000)), 'type': 'function',
                 'function': {'name': 'run_command', 'arguments': json.dumps(args)}}]}
        if len(rows) == 1 and rows[0]['name'] == 'my_agent_capability_probe':
            prompt = json.dumps(payload['messages'], ensure_ascii=False).replace('\\"', '"')
            name, nonce = re.findall(r'Call (\w+) exactly once with nonce ([a-f0-9]+)', prompt)[-1]
            args, kind = {'nonce': nonce}, 'native'
            if name != 'my_agent_capability_probe':
                kind = 'off_list'
            elif 'detail' in rows[0]['parameters']['properties']:
                kind = 'shallow'
                args = json.loads(re.findall(r'Pass these exact arguments: (\{.*?\})\. Do not answer', prompt)[-1])
            finish = 'tool_calls'
            reply = {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': 'probe-call', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}]}
        stream = bool(payload.get('stream'))
        with open(log_file, 'a') as log:
            log.write(json.dumps({'t': time.time(), 'kind': kind, 'done': done, 'names': len(names), 'stream': stream,
                                  'cmd': reply.get('tool_calls', [{}])[0].get('function', {}).get('arguments', ''),
                                  'last_tool': last_tool}, ensure_ascii=False) + '\n')
        usage = {'prompt_tokens': 20, 'completion_tokens': 5, 'total_tokens': 25}
        if not stream:
            raw = json.dumps({'choices': [{'message': reply, 'finish_reason': finish}], 'usage': usage}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        delta = {'role': 'assistant'}
        if reply.get('tool_calls'):
            delta['tool_calls'] = [dict(call, index=0) for call in reply['tool_calls']]
        else:
            delta['content'] = reply['content']
        chunks = [{'id': 'fake', 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                  {'id': 'fake', 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}],
                   'usage': usage}]
        raw = (''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks) + 'data: [DONE]\n\n').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


server = ThreadingHTTPServer(('127.0.0.1', FIXED), Handler)
open(port_file, "w").write(str(server.server_port))
server.serve_forever(poll_interval=0.05)
