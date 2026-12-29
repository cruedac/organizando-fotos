import unittest
from unittest.mock import patch
from PIL import Image

from app.services.racing_clues import Readings
from app.services.racing_motorcycles import enhance, team_words
from app.services.racing_vision import normalize, online_match


class MotorcycleTest(unittest.TestCase):
    rows = [('MotoGP','GP','Test','pdf',(46,'Valentino Rossi','Gauloises Fortuna Yamaha','Yamaha')),
            ('MotoGP','GP','Test','pdf',(15,'Sete Gibernau','Telefonica Movistar Honda','Honda')),
            ('MotoGP','GP','Test','pdf',(45,'Colin Edwards','Telefonica Movistar Honda','Honda'))]

    def test_team_key(self):
        from app.services.racing_vision import team_key
        self.assertEqual(team_key('Repsol Honda Team'), team_key('Repsol Honda'))
        self.assertNotEqual(team_key('Repsol Honda'), team_key('Movistar Honda'))
        self.assertNotEqual(team_key(None), team_key('Honda'))

    def test_fragments(self):
        words = team_words({'gau','oises'},self.rows,normalize)
        self.assertIn('gauloises',words)
        self.assertNotIn('gauloises',team_words({'gau'},self.rows,normalize))
        self.assertIn('movistar',team_words({'ovistar'},self.rows,normalize))
        self.assertIn('telefonica',team_words({'telefinica'},self.rows,normalize))
        self.assertIsNone(online_match(self.rows, 99, set(words)))

    def words(self, **words):
        texts=Readings()
        texts.update(words)
        return texts

    def simulate(self, hits, texts):
        module = 'app.services.racing_motorcycles.'
        with patch(module+'detect',return_value=hits), patch(module+'fluorescent',return_value=[]), \
                patch(module+'search',return_value=dict(observations=[],words={})):
            return enhance(None,Image.new('RGB',(800,600)),texts,self.rows,normalize)

    def test_no_number_from_sponsor(self):
        self.assertFalse(self.simulate([],self.words(Movistar=.96)).pairs)

    def test_local_observations(self):
        hit = dict(number=15,score=.98,votes=2,sector='detector',rect=[40,60,35,25])
        self.assertIn('15',self.simulate([hit],self.words(Movistar=.96)).pairs)
        self.assertFalse(self.simulate([dict(hit,number=99)],Readings()).pairs)
        self.assertFalse(self.simulate([dict(hit,votes=1)],Readings()).pairs)

    def test_no_shared_words_for_multiple_numbers(self):
        texts=self.words(GAU=.97,OISES=.95)
        texts.votes.update([15,46])
        result=self.simulate([],texts)
        self.assertFalse(getattr(result,'approx',{}))
        self.assertFalse(result.vehicle_words)
