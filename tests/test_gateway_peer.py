import unittest, base64, hashlib, hmac
from gateway_peer import verified_peer
class PeerTest(unittest.TestCase):
    def test_validation(self):
        key='p'*32; peer='a'*22; stamp='1700000000'; path='/telegram/auth'
        mac=base64.urlsafe_b64encode(hmac.new(key.encode(), '\n'.join(('peer-v1','POST',path,stamp,peer)).encode(),hashlib.sha256).digest()).decode().rstrip('=')
        h={'X-Arena-Peer':peer,'X-Arena-Peer-Time':stamp,'X-Arena-Peer-Mac':mac}
        for secret,method,p,headers,now,expected in [(key,'POST',path,h,1700000000,'gateway:'+peer),('', 'POST',path,h,1700000000,None),(key,'GET',path,h,1700000000,None),(key,'POST','/other',h,1700000000,None),(key,'POST',path,h,1700000091,None),(key,'POST',path,{**h,'X-Arena-Peer':'b'*22},1700000000,None),(key,'POST',path,{},1700000000,None)]:
            with self.subTest(method=method,path=p,now=now,expected=expected):
                self.assertEqual(verified_peer(secret,method,p,headers,now),expected)
if __name__=='__main__': unittest.main()
