import sys, unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from index_fees import *
class FeeTests(unittest.TestCase):
    def test_latest_first_resume(self):
        s={'start':0,'next':100,'recent_low':1001,'recent_high':1000}
        self.assertEqual(coverage(s),100)
        self.assertEqual(next_fee_range(s,1000,50),(951,1000,'backfill'))
        s['recent_low']=951
        self.assertEqual(coverage(s),150)
        self.assertEqual(next_fee_range(s,1010,50),(1001,1010,'extend'))
        s['recent_high']=1010
        self.assertEqual(coverage(s),160)
        self.assertEqual(next_fee_range(s,1010,10000),(100,950,'backfill'))
        s['recent_low']=100
        self.assertEqual(coverage(s),1011)
        self.assertIsNone(next_fee_range(s,1010,50))
    def test_pair_direct(self):
        a,b,c='0x'+'1'*40,'0x'+'2'*40,'0x'+'3'*40
        tx={'to':C,'from':a,'input':A+b[2:].rjust(64,'0')+format(10000,'064x')}
        self.assertEqual(classify_direct(tx,[(a,b,10000),(a,c,700)],[True]),[1])
        self.assertEqual(classify_direct(tx,[(a,b,10000)],[]),[])
        self.assertIsNone(classify_direct(tx,[(a,b,10000),(a,c,701)],[True]))
        self.assertIsNone(classify_direct({'to':b},[(a,b,10000),(a,c,700)],[True]))
        self.assertTrue(pair((a,b,10001),(a,c,700)))
        self.assertTrue(pair((a,b,10000),(a,ZERO,700)))
        self.assertFalse(pair((a,ZERO,10000),(a,c,700)))
    def test_transfer_from(self):
        a,b,c='0x'+'1'*40,'0x'+'2'*40,'0x'+'3'*40
        tx={'to':C,'from':c,'input':F+a[2:].rjust(64,'0')+b[2:].rjust(64,'0')+format(10000,'064x')}
        self.assertEqual(classify_direct(tx,[(a,b,10000),(a,c,5000)],[True]),[1])
    def test_trace(self):
        a,b,c='0x'+'1'*40,'0x'+'2'*40,'0x'+'3'*40
        def l(x,y,v): return {'address':C,'topics':[T,padded(x),padded(y)],'data':'0x'+format(v,'064x')}
        f={'to':C,'from':a,'input':A+b[2:].rjust(64,'0')+format(10000,'064x'),'logs':[l(a,b,10000),l(a,c,700)]}
        self.assertEqual(classify_trace({'calls':[f]},[(a,b,10000),(a,c,700)],[True]),[1])
        self.assertIsNone(classify_trace({'calls':[f]},[(a,b,10000)],[True]))
if __name__=='__main__': unittest.main()
