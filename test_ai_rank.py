import tempfile, unittest, threading, json
from pathlib import Path
from unittest.mock import patch
import ai_rank as a

def job(description='Bachelor in Computer Science, 0-2 years experience'):
    return dict(source_key='source',listing_id='listing',job_id='job',title='Junior developer',description=description)

class AIRankTests(unittest.TestCase):
    def test_cache_and_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'jobs.sqlite3';j=job()
            a.save(path,j,{'verdict':'fit','valid':True,'score':90})
            self.assertIn(a.key(j),a.cached(path));self.assertNotIn(a.key(job('Updated requirement')),a.cached(path));self.assertFalse(path.exists())
    def test_cached_skips_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'jobs.sqlite3';j=job();a.save(path,j,{'valid':True,'verdict':'fit'})
            with patch.object(a,'snapshot',return_value=[j]),patch.object(a,'ready') as ready:
                events=[];a.pending(path,events.append,threading.Event());ready.assert_not_called();self.assertEqual(events[-1][0],'done')
    def test_new_job_ranked_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'jobs.sqlite3';j=job();r=dict(verdict='review',valid=True,score=45)
            with patch.object(a,'snapshot',return_value=[j]),patch.object(a,'ready'),patch.object(a,'evaluate',return_value=r) as evaluate,patch.object(a,'api'):
                a.pending(path,lambda e:None,threading.Event());a.pending(path,lambda e:None,threading.Event());evaluate.assert_called_once()
    def test_hard_gate(self):
        j=job('Requirements\n5+ years of software development experience');r=dict(verdict='fit',barrier='none',requirements=4,skills=4,transfer=4,role=4,evidence='5+ years',reason='Fit')
        value=a.grade(json.dumps(r),j,'B');self.assertEqual(value['verdict'],'reject');self.assertEqual(value['score'],0)
    def test_missing_description_no_api(self):
        with patch.object(a,'api') as api:
            self.assertEqual(a.evaluate(job(''))['verdict'],'review');api.assert_not_called()

    def test_application_rule(self):
        j=dict(job(),status='open')
        for verdict,score,valid,expected in [
            ('fit',60,True,True),('review',69,True,True),('review',59.9,True,False),
            ('stretch',99,True,False),('reject',90,True,False),('fit',None,True,False),
            ('fit',80,False,False),('fit',True,True,False)]:
            self.assertEqual(a.application_candidate(j,dict(verdict=verdict,score=score,valid=valid)),expected)
        self.assertFalse(a.application_candidate(dict(j,status='closed'),dict(verdict='fit',score=100,valid=True)))
    def test_v2_pipeline_matches_correction(self):
        j=job('Requirements\nMinimum 4 years of experience (Python preferred)')
        base=dict(verdict='review',score=69,barrier='over_two',model_verdict='reject',valid=True,verified=True,uncapped=85,requirements=3,evidence='Minimum 4 years of experience',reason='Needs more experience')
        self.assertEqual(a.corrected_result(j,base)['verdict'],'reject')
        self.assertEqual(a.corrected_result(j,base)['score'],0)
    def test_prior_cache_not_current(self):
        self.assertNotEqual(a.key(job()),a.key(job(),a.OLD_VERSION))
