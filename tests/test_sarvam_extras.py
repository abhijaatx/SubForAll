import unittest
from core import sarvam_extras as sx

class _Resp:
    status_code=200; text=""; headers={}
    def __init__(self,body): self._body=body
    def json(self): return self._body

class _Session:
    def __init__(self): self.calls=[]
    def request(self,method,url,headers=None,json=None,data=None,timeout=None):
        self.calls.append((method,url,json))
        return _Resp({"ok":True,"echo":json})

class ExtrasTests(unittest.TestCase):
    def test_all_three_products(self):
        s=_Session()
        sx.transliterate("namaste","hi-IN","en-IN",api_key="test",http_session=s)
        sx.identify_language("வணக்கம்",api_key="test",http_session=s)
        sx.generate_title("chai scene","Tamil",api_key="test",http_session=s)
        urls=[c[1] for c in s.calls]
        self.assertTrue(urls[0].endswith("/transliterate"))
        self.assertTrue(urls[1].endswith("/text-lid"))
        self.assertTrue(urls[2].endswith("/v1/chat/completions"))
        self.assertEqual(s.calls[2][2]["model"],"sarvam-105b")

if __name__=="__main__":
    unittest.main()
