import unittest, tempfile
from unittest.mock import patch
import app, reader
class Checks(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old=app.db
        self.addCleanup(setattr,app,'db',self.old)
        app.db=app.Path(self.tmp.name)/'test.db'
        self.s=app.desk({})['state']
    def act(self,op,**kw):
        self.s=app.desk(dict(op=op,version=self.s['version'],**kw))['state']
    def test_week(self):
        self.act('week')
        self.assertEqual([x['status'] for x in self.s['rows']],'Paid Paid Blocked Review Review Review Paid Blocked'.split())
        self.assertEqual([x['po'] for x in self.s['rows']],['PO-'+str(n) for n in (101,102,101,103,104,105,106,107)])
        for i in (3,4,7):
            with self.assertRaises(app.HTTPException):self.act('approve',i=i)
        self.act('approve',i=5)
        self.assertEqual(sum(x['amount'] for x in self.s['ledger']),18000)
        with self.assertRaises(app.HTTPException):self.act('approve',i=5)
        self.act('reject',i=4)
        self.assertEqual(len(self.s['ledger']),4)
    def test_stale(self):
        stale=self.s['version'];self.act('submit',raw=app.week[0])
        with self.assertRaises(app.HTTPException):app.desk(dict(op='reset',version=stale))
    def test_second_id(self):
        self.act('submit',raw=app.week[0]);self.act('submit',raw=app.week[0].replace('001\n','999\n'))
        self.assertEqual(len(self.s['ledger']),1)
    def test_uncertainty(self):
        for raw in [app.week[0]+'\nAmount: 1',app.week[0].replace('Invoice','Invoce'),app.week[0].replace('TEST-1001','TEST-9888')]:
            self.act('submit',raw=raw)
        self.assertFalse(self.s['ledger'])
    def test_pdf(self):
        raw,_=reader.extract((app.root/'examples/sample.pdf').read_bytes(),False)
        self.act('submit',raw=raw)
        self.assertEqual(self.s['ledger'][0]['amount'],1200)
    @unittest.skipUnless(reader.ocr,'Install optional Tesseract')
    def test_ocr(self):
        raw,_=reader.extract((app.root/'examples/scan.png').read_bytes(),False)
        self.act('submit',raw=raw)
        self.assertEqual(self.s['ledger'][0]['account'],'TEST-1004')
    def test_model_stub(self):
        import io
        fake={'candidates':[{'content':{'parts':[{'text':'{"id":"INV-001","supplier":"Shree Traders","po":"PO-101","amount":5000,"account":"TEST-9999"}'}]}}]}
        with patch.dict(app.os.environ,GEMINI_API_KEY='dummy'),patch('urllib.request.urlopen',return_value=io.BytesIO(app.json.dumps(fake).encode())):
            raw,_=reader.extract(b'Demo',True)
        self.act('submit',raw=raw)
        self.assertEqual(self.s['rows'][0]['status'],'Review')
if __name__=='__main__':unittest.main()
