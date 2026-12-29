import unittest

from app.services.racing_clues import Readings
from app.services.racing_dorsal import refine, suggestions


class NumberReviewTest(unittest.TestCase):
    def setUp(self):
        self.obs = Readings()
        self.obs['54'] = .97
        self.obs.votes[54] = 1
        self.extra = dict(words={}, observations=[dict(
            number=54, rect=[20,30,40,50], sector=2, votes=3, score=.98)])
        self.rows = [('WorldSBK', 'Round', 'Circuit', 'source', (54, 'Test Rider', 'Team X', 'X'))]

    def test_consensus_and_crop(self):
        texts, items = refine(self.obs, self.extra, self.rows)
        self.assertEqual(self.obs.votes[54], 1)
        self.assertEqual(items[0]['rect'], [20,30,40,50])
        self.assertEqual(items[0]['level'], 'Alta')
        self.assertEqual(suggestions(None,texts,self.rows,2024,'WorldSBK')[0][0], 54)

    def test_ambiguity_and_duplicates(self):
        texts, items = refine(self.obs, self.extra, self.rows)
        self.assertEqual(suggestions(None,texts,self.rows*2,2024,'WorldSBK'), [])
        self.assertEqual(suggestions(None,texts,self.rows,2024,'ELMS'), [])
        texts['Honda'] = .98
        self.assertEqual(suggestions(None,texts,self.rows,2024,'WorldSBK'), [])

    def test_unregistered_number(self):
        rows = [(*self.rows[0][:4], (12,'Other Rider','Team','X'))]
        texts, items = refine(self.obs, self.extra, rows)
        self.assertFalse(items[0]['valid'])
        self.assertEqual(suggestions(None,texts,rows,2024,'WorldSBK'), [])
