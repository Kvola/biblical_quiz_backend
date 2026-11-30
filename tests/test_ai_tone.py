# -*- coding: utf-8 -*-
"""Ton d'un passage suggéré par IA : cache gratuit, quota, refus, correction à la main.

Aucun appel réel à Claude : ``_call_claude`` est remplacé.
"""
import json
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import HttpCase, TransactionCase, tagged
from odoo.tools import mute_logger

from ..game import ai_tone
from ..models.bq_ai import AiCallError, AiRefusal, BqAiChapter

API = '/quiz-biblique/api/v1'
KEY_A, KEY_B = 'appareil-ton-00000000001', 'appareil-ton-00000000002'


def fake_claude(tone='love', fail=None):
    """Remplace ``_call_claude`` : répond ``{'tone': tone}`` (ou lève ``fail``)."""
    calls = []

    def _call(self, system, message, schema, effort, **kw):
        calls.append(dict(kw, system=system, message=message, schema=schema, effort=effort))
        if fail:
            raise fail
        return ({'tone': tone}, 900, 6, 'claude-haiku-5-5')
    return patch.object(BqAiChapter, '_call_claude', _call), calls


class ToneCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Tone = cls.env['bq.ai.tone'].sudo()
        cls.Log = cls.env['bq.ai.tone.request'].sudo()
        cls.Param = cls.env['ir.config_parameter'].sudo()
        cls.Param.set_param('biblical_quiz.anthropic_api_key', 'sk-test')
        cls.dev_a = cls.env['bq.ai.device'].sudo()._for_key(KEY_A)
        cls.dev_b = cls.env['bq.ai.device'].sudo()._for_key(KEY_B)

    def classify(self, ref, device=None, ip='ip1', **fake):
        patcher, calls = fake_claude(**fake)
        with patcher:
            record, cached = self.Tone._classify(device or self.dev_a, ip, ref)
        return record, cached, calls

    def refused(self, ref, device=None, ip='ip1', **fake):
        """Le motif du refus. Pas assertRaises : il annulerait la trace qu'on veut voir."""
        patcher, calls = fake_claude(**fake)
        with patcher:
            try:
                self.Tone._classify(device or self.dev_a, ip, ref)
            except AiRefusal as e:
                return e.reason
        self.fail("aucun refus pour %r" % ref)

    def remaining(self, device=None):
        return self.Tone._quota_info(device or self.dev_a)['remaining']


@tagged('post_install', '-at_install')
class TestAiTone(ToneCase):

    def test_classement_puis_cache_gratuit(self):
        self.assertEqual(self.remaining(), 20)
        record, cached, calls = self.classify('43:3:16')
        self.assertEqual((record.tone, cached, record.code, record.book), ('love', False, '43:3:16', 43))
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual((call['model'], call['effort'], call['timeout']), ('claude-haiku-5-5', 'low', 30.0))
        self.assertIs(call['schema'], ai_tone.TONE_SCHEMA)
        self.assertIn('Car Dieu a tant aimé le monde', call['message'])      # le texte du serveur
        self.assertIn('For God so loved the world', call['message'])
        self.assertEqual((record.model, record.input_tokens, record.output_tokens), ('claude-haiku-5-5', 900, 6))
        self.assertAlmostEqual(record.cost, (900 * 0.10 + 6 * 0.50) / 1e6, places=7)
        self.assertEqual(self.remaining(), 19)
        log = self.Log.search([])
        self.assertEqual((log.state, log.tone_id, log.code), ('done', record, '43:3:16'))
        # Le même passage, pour un autre lecteur, et même service suspendu puis sans clé : gratuit.
        self.Param.set_param('biblical_quiz.ai_suspended', 'True')
        again, cached, calls = self.classify('43:3:16-16', device=self.dev_b, tone='joy')
        self.assertEqual((again, cached, calls, again.tone), (record, True, [], 'love'))
        self.Param.set_param('biblical_quiz.anthropic_api_key', False)
        with patch.dict('os.environ', {'ANTHROPIC_API_KEY': ''}):
            self.assertEqual(self.classify('43:3:16')[:2], (record, True))
            info = self.Tone._quota_info(self.dev_b)
            self.assertEqual((info['enabled'], info['remaining'], info['daily']), (False, 0, 20))
        self.assertEqual(record.hits, 2)
        self.assertEqual(self.Tone._quota_info(self.dev_a)['remaining'], 0)    # suspendu : rien de nouveau
        self.Param.set_param('biblical_quiz.ai_suspended', False)
        self.Param.set_param('biblical_quiz.anthropic_api_key', 'sk-test')
        self.assertEqual((self.remaining(), self.remaining(self.dev_b)), (19, 20))
        self.assertEqual(len(self.Log.search([])), 1)

    def test_normalisation_et_plusieurs_chapitres(self):
        record, _cached, _calls = self.classify('43:3:16-16')
        self.assertEqual(record.code, '43:3:16')
        self.assertEqual(self.classify(' 43:3:16 ')[:2], (record, True))
        cross, cached, calls = self.classify('1:1:31-2:3', tone='majesty')
        self.assertEqual((cross.code, cross.tone, cached), ('1:1:31-2:3', 'majesty', False))
        self.assertIn('1:31. ', calls[0]['message'])
        self.assertIn('2:3. ', calls[0]['message'])
        self.assertEqual(cross.ref_label, 'Genèse 1:31–2:3')
        self.assertEqual(self.classify('1:1:31-2:3')[:2], (cross, True))

    def test_references_refusees(self):
        for bad in (None, '', 'x', '43:3', '43:3-4', '0:1:1', '67:1:1', '43:22:1', '43:3:37',  # mal formées, inexistantes
                    '43:3:18-16', '43:4:1-3:36',                                            # à l'envers
                    '19:119:1-41', '1:1:1-2:25'):                                           # plus de 40 versets
            self.assertEqual(self.refused(bad), 'bad_ref', bad)
        self.assertEqual(self.classify('19:119:1-40')[0].code, '19:119:1-40')
        self.assertFalse(self.Log.search([('state', '=', 'refused')]))            # rien de compté
        self.assertEqual(self.remaining(), 19)

    def test_quota_par_appareil_et_plafonds(self):
        self.Param.set_param('biblical_quiz.ai_tone_daily_quota', '2')
        self.classify('43:3:16')
        self.classify('43:3:17')
        self.assertEqual(self.remaining(), 0)
        self.assertEqual(self.refused('43:3:18'), 'quota')
        self.assertEqual(self.Log.search_count([('state', '=', 'refused')]), 1)    # trace, sans appel
        self.assertFalse(self.Tone.search([('code', '=', '43:3:18')]))
        self.assertEqual(self.classify('43:3:17')[1], True)                        # déjà classé : toujours servi
        # Par réseau.
        self.Param.set_param('biblical_quiz.ai_tone_ip_daily_cap', '2')
        self.assertEqual(self.refused('43:3:18', device=self.dev_b, ip='ip1'), 'network_quota')
        # Serveur entier.
        self.Param.set_param('biblical_quiz.ai_tone_global_cap', '2')
        self.assertEqual(self.refused('43:3:18', device=self.dev_b, ip='ip2'), 'server_quota')
        self.assertEqual(self.Tone._quota_info(self.dev_b)['limited'], 'server_quota')
        self.Param.set_param('biblical_quiz.ai_tone_global_cap', '0')
        self.assertEqual(self.refused('43:3:19', device=self.dev_b, ip='ip2'), 'server_quota')
        # Quota des chapitres : intact.
        self.assertEqual(self.env['bq.ai.chapter'].sudo()._quota_info(self.dev_a)['remaining'], 3)

    def test_appareil_bloque_sans_cle_suspendu(self):
        self.classify('43:3:16')
        self.dev_a.blocked = True
        self.assertEqual(self.refused('43:3:17'), 'blocked')
        self.assertEqual(self.classify('43:3:16')[1], True)                       # le cache reste servi
        self.assertEqual(self.Tone._quota_info(self.dev_a)['limited'], 'blocked')
        self.Param.set_param('biblical_quiz.ai_suspended', 'True')
        self.assertEqual(self.refused('43:3:17', device=self.dev_b), 'disabled')
        self.Param.set_param('biblical_quiz.ai_suspended', False)
        self.Param.set_param('biblical_quiz.anthropic_api_key', False)
        with patch.dict('os.environ', {'ANTHROPIC_API_KEY': ''}):
            self.assertEqual(self.refused('43:3:17', device=self.dev_b), 'not_configured')
        with self.assertRaises(AiRefusal):
            self.env['bq.ai.device'].sudo()._for_key('court')

    def test_reponse_invalide_ou_panne_rien_en_cache_rien_compte(self):
        self.assertEqual(self.refused('43:3:16', tone='anger'), 'unavailable')
        self.assertFalse(self.Tone.search([]))
        self.assertEqual(self.remaining(), 20)
        failed = self.Log.search([])
        self.assertEqual((failed.state, failed.input_tokens, failed.tone_id.id), ('failed', 900, False))
        self.assertIn('ton inconnu', failed.error)
        self.assertGreater(failed.cost, 0)                                       # dépense réelle, au journal
        self.assertEqual(self.refused('43:3:16', tone=None), 'unavailable')
        self.assertEqual(self.refused('43:3:16', fail=AiCallError('service indisponible', retry=True)),
                         'unavailable')
        with mute_logger('odoo.addons.biblical_quiz_backend.models.bq_ai_tone'):
            self.assertEqual(self.refused('43:3:16', fail=RuntimeError('boum')), 'unavailable')
        self.assertFalse(self.Tone.search([]))
        self.assertEqual(self.remaining(), 20)
        self.assertEqual(self.Log.search([]).mapped('state'), ['failed'] * 4)
        self.assertEqual(self.classify('43:3:16')[0].tone, 'love')               # puis ça marche

    def test_demande_interrompue_rendue_au_quota(self):
        # Processus arrêté pendant l'appel : la demande reste « en cours ».
        self.Param.set_param('biblical_quiz.ai_tone_daily_quota', '1')
        Log = self.Log
        fresh = Log.create({'device_id': self.dev_a.id, 'ip_hash': 'ip1', 'code': '43:3:16', 'state': 'pending'})
        self.assertEqual(self.remaining(), 0)                                    # appel en cours : place réservée
        old = Log.create({'device_id': self.dev_b.id, 'ip_hash': 'ip1', 'code': '43:3:17', 'state': 'pending'})
        self.env.cr.execute("UPDATE bq_ai_tone_request SET create_date = now() at time zone 'UTC' - interval '6 minutes'"
                            " WHERE id IN %s", [(fresh.id, old.id)])
        Log.invalidate_model(['create_date'])
        self.assertEqual(self.remaining(), 1)                                    # rendue au bout de 5 minutes
        self.assertEqual(self.classify('43:3:18')[0].tone, 'love')
        self.assertEqual(self.Tone._cron_expire_stale(), 2)
        self.assertEqual((fresh | old).mapped('state'), ['failed', 'failed'])
        self.assertEqual(old.error, "interrompue")
        self.assertEqual(self.Tone._cron_expire_stale(), 0)
        self.assertTrue(self.env.ref('biblical_quiz_backend.cron_ai_tone_expire').active)

    def test_correction_a_la_main(self):
        record, _cached, _calls = self.classify('43:3:16')
        self.assertFalse(record.overridden)
        record.tone = 'hope'
        self.assertTrue(record.overridden)
        again, cached, calls = self.classify('43:3:16', tone='warning')
        self.assertEqual((again.tone, cached, calls), ('hope', True, []))
        # Saisi d'avance dans le back-office : normalisé, servi tel quel.
        manual = self.Tone.create({'code': '19:23:1-1', 'tone': 'peace'})
        self.assertEqual((manual.code, manual.book, manual.overridden), ('19:23:1', 19, True))
        self.assertEqual(self.classify('19:23:1', tone='zeal')[:2], (manual, True))
        with self.assertRaises(UserError):
            self.Tone.create({'code': '43:3', 'tone': 'peace'})
        with self.assertRaises(UserError):
            manual.code = '19:23:2'

    def test_appels_reels_avec_les_bons_parametres(self):
        """Ce que ``_call_claude`` envoie vraiment à l'API (client remplacé : aucun appel)."""
        sent = []

        class Response:
            stop_reason, model = 'end_turn', 'claude-haiku-5-5'
            usage = type('U', (), {'input_tokens': 800, 'output_tokens': 5})()
            content = [type('B', (), {'type': 'text', 'text': '{"tone": "peace"}'})()]

        class Client:
            def __init__(self, timeout, retries):
                sent.append({'timeout': timeout, 'retries': retries})
                self.beta = type('Beta', (), {'messages': self})()

            def create(self, **kw):
                sent.append(kw)
                return Response()

        with patch.object(BqAiChapter, '_client', lambda self, timeout=180.0, retries=1: Client(timeout, retries)):
            record, cached = self.Tone._classify(self.dev_a, 'ip1', '19:23:1-2')
            Chapter = self.env['bq.ai.chapter'].sudo()
            Chapter._call_claude('s', 'm', {'type': 'object'}, 'high')
        self.assertEqual((record.tone, cached, record.input_tokens), ('peace', False, 800))
        self.assertEqual(sent[0], {'timeout': 30.0, 'retries': 0})
        tone_call = sent[1]
        self.assertEqual((tone_call['model'], tone_call['max_tokens']), ('claude-haiku-5-5', 4000))
        self.assertEqual(tone_call['output_config']['effort'], 'low')
        self.assertEqual(tone_call['output_config']['format'], {'type': 'json_schema', 'schema': ai_tone.TONE_SCHEMA})
        self.assertNotIn('fallbacks', tone_call)                  # pas de repli serveur pour Haiku
        # Les chapitres : inchangés (modèle des réglages, repli serveur, délai par défaut).
        self.assertEqual(sent[2], {'timeout': 180.0, 'retries': 1})
        self.assertEqual((sent[3]['model'], sent[3]['max_tokens'], sent[3]['fallbacks']),
                         ('claude-opus-5-5', 16000, 'default'))


@tagged('post_install', '-at_install')
class TestAiToneApi(HttpCase):

    def call(self, **params):
        r = self.url_open(API + '/ai/tone', data=json.dumps({'jsonrpc': '2.0', 'method': 'call', 'params': params}),
                          headers={'Content-Type': 'application/json'})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertNotIn('error', body, body)
        return body['result']

    def test_route(self):
        self.env['ir.config_parameter'].sudo().set_param('biblical_quiz.anthropic_api_key', 'sk-test')
        patcher, calls = fake_claude(tone='hope')
        with patcher:
            first = self.call(device=KEY_A, ref='45:8:28-28')
            again = self.call(device=KEY_B, ref='45:8:28')
            bad_ref = self.call(device=KEY_A, ref='45:8:99')
            bad_device = self.call(device='x', ref='45:8:28')
        self.assertEqual((first['success'], first['tone'], first['cached']), (True, 'hope', False))
        self.assertEqual(first['quota'], {'enabled': True, 'daily': 20, 'remaining': 19, 'limited': ''})
        self.assertEqual((again['tone'], again['cached'], again['quota']['remaining']), ('hope', True, 20))
        self.assertEqual(len(calls), 1)
        self.assertEqual((bad_ref['error_code'], bad_ref['error']['details']['reason']), ('AI_BAD_REF', 'bad_ref'))
        self.assertEqual(bad_device['error_code'], 'AI_BAD_DEVICE')
        patcher, _calls = fake_claude(tone='colère')
        with patcher:
            broken = self.call(device=KEY_A, ref='45:8:31')
        self.assertEqual((broken['error_code'], broken['error']['details']['reason']), ('AI_UNAVAILABLE', 'unavailable'))
        self.assertTrue(broken['message'])
