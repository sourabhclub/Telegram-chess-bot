import ast, base64, hashlib, hmac, os, time, unittest
from pathlib import Path
from types import SimpleNamespace
from gateway_peer import wsgi_peer
class HandshakeTest(unittest.TestCase):
    def setUp(self):
        self.key='k'*64; self.peer='a'*22; self.stamp=str(int(time.time())); self.path='/socket.io/'
        mac=base64.urlsafe_b64encode(hmac.new(self.key.encode(), '\n'.join(('peer-v1','GET',self.path,self.stamp,self.peer)).encode(),hashlib.sha256).digest()).decode().rstrip('=')
        self.env=dict(PATH_INFO=self.path,REQUEST_METHOD='GET',REMOTE_ADDR='127.0.0.1',HTTP_X_ARENA_PEER=self.peer,HTTP_X_ARENA_PEER_TIME=self.stamp,HTTP_X_ARENA_PEER_MAC=mac)
        self.calls=[]; self.denied=None; self.status=None; self.logs=[]; self.sockets={}
        def rate(key,limit): self.calls.append((key,limit)); return key[0]!=self.denied
        tree=ast.parse(Path('server.py').read_text()); fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='protect_engine_handshake')
        ns=dict(os=SimpleNamespace(environ={'GATEWAY_PEER_KEY':self.key}),wsgi_peer=wsgi_peer,rate_allowed=rate,SOCKET_CONNECTION_MAX=200,SOCKET_PENDING_MAX=50,socketio=SimpleNamespace(server=SimpleNamespace(eio=SimpleNamespace(sockets=self.sockets))),abuse_notice=self.logs.append,ALLOWED_ORIGINS=set(),_socket_wsgi=lambda e,s:[b'forward'])
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'server.py','exec'),ns); self.run_guard=ns[fn.name]
    def response(self,status,headers): self.status=status; self.headers=dict(headers)
    def test_signed(self):
        self.assertEqual(self.run_guard(self.env,self.response),[b'forward']); self.assertEqual(self.calls[0],(('engine-handshake','gateway:'+self.peer),600)); self.assertEqual(self.calls[1],(('engine-handshake-total',),900))
    def test_forged(self):
        self.env['HTTP_X_ARENA_PEER_MAC']='x'*43; self.run_guard(self.env,self.response); self.assertEqual(self.calls[0][0][1],'127.0.0.1')
    def test_missing(self):
        self.env.pop('HTTP_X_ARENA_PEER_MAC'); self.assertEqual(wsgi_peer(self.key,self.env),'127.0.0.1')
    def test_peer_limit(self):
        self.denied='engine-handshake'; self.run_guard(self.env,self.response); self.assertEqual(self.status,'429 Too Many Requests'); self.assertEqual(self.headers['X-Arena-Limit'],'peer_limit'); self.assertEqual(self.headers['Retry-After'],'60')
    def test_global(self):
        self.denied='engine-handshake-total'; self.run_guard(self.env,self.response); self.assertEqual(self.headers['X-Arena-Limit'],'global_limit')
    def test_capacity(self):
        self.sockets.update(dict.fromkeys(range(250))); self.run_guard(self.env,self.response); self.assertEqual(self.headers['X-Arena-Limit'],'capacity'); self.assertFalse(self.calls)
    def test_existing(self):
        self.env['QUERY_STRING']='sid=existing'; self.assertEqual(self.run_guard(self.env,self.response),[b'forward']); self.assertFalse(self.calls)
