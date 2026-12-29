import tempfile,threading,unittest
from pathlib import Path
from unittest.mock import patch
import ai_rank as a
import weighted_rank as w

def job(text='Requirements\nComputer Science degree'):
    return dict(source_key='s',listing_id='l',job_id='j',title='Developer',description=text,status='open',location='Israel',employer='Example')

def base(verdict='fit',score=55,valid=True):
    return dict(verdict=verdict,score=score,valid=valid,reason='test',evidence='degree')

class SelectiveTests(unittest.TestCase):
    def test_gate_skips_other_cases(self):
        with patch.object(w,'estimate') as estimate:
            for r in [base('reject',0),base('stretch',55),base('fit',60),base('review',90),base('review',None),base('review',False),base('fit',55,False)]:
                self.assertEqual(a.selective_result(job(),r)['score'],r['score'])
            a.selective_result(job(''),base())
            estimate.assert_not_called()
    def test_rescue_keeps_verdict_and_trace(self):
        with patch.object(w,'estimate',return_value=dict(score=90,status='Estimated',strengths=['proof'])) as estimate:
            r=a.selective_result(job(),base('review'))
            self.assertEqual((r['verdict'],r['score'],r['b_v2_score'],r['weighted_score'],r['second_pass_status']),('review',90,55,90,'rescued'))
            self.assertTrue(a.application_candidate(job(),r));estimate.assert_called_once()
    def test_hard_legacy_gap_cannot_rescue(self):
        with patch.object(w,'estimate',return_value=dict(score=90,status='Experience shortfall',experience_rule={'minimum_years':3})):
            self.assertEqual(a.selective_result(job(),base())['score'],55)
    def test_invalid_weighted_does_not_promote(self):
        with patch.object(w,'estimate',side_effect=ValueError('no grounded evidence')):
            r=a.selective_result(job(),base());self.assertEqual(r['score'],55);self.assertEqual(r['second_pass_status'],'no_score')
    def test_transport_retry_preserves_first_pass(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'jobs.sqlite3';j=job();a.save(path,j,base(),version=a.B_V2_VERSION)
            with patch.object(a,'snapshot',return_value=[j]),patch.object(a,'ready'),patch.object(a,'api'),patch.object(a,'evaluate') as first,patch.object(w,'estimate',side_effect=[OSError('down'),dict(score=80,status='Estimated')]) as second:
                a.pending(path,lambda e:None,threading.Event())
                self.assertEqual(a.cached(path)[a.key(j)]['second_pass_status'],'retry')
                a.pending(path,lambda e:None,threading.Event())
                a.pending(path,lambda e:None,threading.Event())
                self.assertEqual(a.cached(path)[a.key(j)]['score'],80);first.assert_not_called();self.assertEqual(second.call_count,2)
    def test_migration_skips_first_and_second_when_high(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'jobs.sqlite3';j=job();a.save(path,j,base('fit',80),version=a.B_V2_VERSION)
            self.assertTrue(a.application_candidate(j,a.visible_result(a.cached(path),j)))
            with patch.object(a,'snapshot',return_value=[j]),patch.object(a,'ready') as ready,patch.object(a,'evaluate') as first,patch.object(w,'estimate') as second:
                a.pending(path,lambda e:None,threading.Event())
                ready.assert_not_called();first.assert_not_called();second.assert_not_called()
            self.assertEqual(a.cached(path)[a.key(j)]['score'],80)
    def test_old_low_cache_requires_only_weighted(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'jobs.sqlite3';j=job();a.save(path,j,base(),version=a.B_V2_VERSION)
            with patch.object(a,'snapshot',return_value=[j]),patch.object(a,'ready'),patch.object(a,'api'),patch.object(a,'evaluate') as first,patch.object(w,'estimate',return_value=dict(score=75,status='Estimated')) as second:
                a.pending(path,lambda e:None,threading.Event())
                a.pending(path,lambda e:None,threading.Event())
                first.assert_not_called();second.assert_called_once()
            self.assertEqual(a.cached(path)[a.key(j)]['score'],75)
    def test_weighted_formula(self):
        self.assertEqual(w.local_overall(dict(technical=85,experience=90,career=95)),89)
        self.assertEqual(w.work_floor('Requirements\n5+ years of experience')[0],5)
