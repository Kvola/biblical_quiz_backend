# -*- coding: utf-8 -*-
"""Ton d'un passage suggéré par IA, pour le partage d'un verset en image.

L'application propose un thème de couleurs d'après le ton du verset (hors ligne,
par mots-clés). « Suggestion par l'IA » : le serveur fait classer le passage par
Claude, UNE fois pour tous les lecteurs (cache ``bq.ai.tone``).

Un passage déjà classé est gratuit : servi sans quota ni appel, même service
suspendu ou sans clé. Seul un classement NOUVEAU consomme le quota du jour de
l'appareil (à part de celui des chapitres : l'appel est minuscule). L'appel est
fait dans la requête du téléphone (40 versets au plus, réponse d'un mot).

Une correction dans le back-office l'emporte et n'est jamais écrasée.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..game import ai_tone
from ..game.questions import ref_label
from .bq_ai import AiCallError, AiRefusal, _testing, price_of
from .bq_config import bq_param

_logger = logging.getLogger(__name__)

TONE_MODEL = 'claude-haiku-5-5'
TONE_TIMEOUT = 30.0         # secondes : le téléphone attend la réponse
TONE_MAX_TOKENS = 4000      # réflexion adaptative comprise ; la réponse tient en un mot
TONE_EFFORT = 'low'
STALE_MINUTES = 5           # « pending » plus vieux : processus arrêté pendant l'appel (délai 30 s)


class BqAiTone(models.Model):
    _name = 'bq.ai.tone'
    _description = "Ton d'un passage (suggéré par IA)"
    _order = 'id desc'
    _rec_name = 'ref_label'

    code = fields.Char("Référence (code)", required=True, index=True,
                       help="Forme normalisée : « 43:3:16 », « 43:3:16-18 », « 1:1:31-2:3 ».")
    book = fields.Integer("Livre (1-66)", readonly=True, index=True)
    ref_label = fields.Char("Passage", compute='_compute_texts')
    text_fr = fields.Text("Texte (Segond 1910)", compute='_compute_texts')
    text_en = fields.Text("Texte (King James)", compute='_compute_texts')
    tone = fields.Selection(ai_tone.TONE_LABELS, "Ton", required=True, index=True)
    overridden = fields.Boolean(
        "Corrigé à la main", readonly=True,
        help="Le ton a été choisi dans le back-office : il est servi tel quel et jamais remplacé.")
    model = fields.Char("Modèle", readonly=True)
    input_tokens = fields.Integer("Jetons en entrée", readonly=True)
    output_tokens = fields.Integer("Jetons en sortie", readonly=True)
    cost = fields.Float("Coût estimé ($)", digits=(12, 6), compute='_compute_cost', store=True, aggregator='sum')
    hits = fields.Integer("Servi (fois)", readonly=True, default=0,
                          help="Demandes servies depuis le cache, sans nouvel appel.")

    _code_unique = models.Constraint('UNIQUE(code)', "Ce passage est déjà classé.")

    @api.depends('code')
    def _compute_texts(self):
        for t in self:
            try:
                t.ref_label = ref_label(t.code, 'fr')
                t.text_fr = ai_tone.passage_text(t.code, 'fr')
                t.text_en = ai_tone.passage_text(t.code, 'en')
            except (ValueError, TypeError):
                t.ref_label, t.text_fr, t.text_en = t.code, False, False

    @api.depends('model', 'input_tokens', 'output_tokens')
    def _compute_cost(self):
        for t in self:
            price = price_of(t.model)
            t.cost = (t.input_tokens * price[0] + t.output_tokens * price[1]) / 1e6 if price else 0.0

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            try:
                vals['code'] = ai_tone.tone_code(vals.get('code'))
            except ValueError as e:
                raise UserError(_("Référence invalide : « livre:chapitre:verset », 40 versets au plus "
                                  "(ex. 43:3:16 ou 43:3:16-18).")) from e
            vals['book'] = int(vals['code'].split(':')[0])
            if not self.env.context.get('bq_ai_tone_auto'):
                vals['overridden'] = True       # saisi à la main dans le back-office
        return super().create(vals_list)

    def write(self, vals):
        if 'code' in vals:
            raise UserError(_("La référence d'un passage classé ne se change pas : créez-en un autre."))
        if 'tone' in vals and not self.env.context.get('bq_ai_tone_auto'):
            vals = dict(vals, overridden=True)
        return super().write(vals)

    # ------------------------------------------------------------------ quota
    @api.model
    def _stale_limit(self):
        return fields.Datetime.subtract(fields.Datetime.now(), minutes=STALE_MINUTES)

    @api.model
    def _today_count(self, domain):
        # Une demande « en cours » depuis trop longtemps (processus arrêté pendant l'appel)
        # ne compte plus : l'appareil ne perd pas une suggestion du jour pour rien.
        return self.env['bq.ai.tone.request'].search_count(domain + [
            ('day', '=', fields.Date.context_today(self)),
            '|', ('state', '=', 'done'), '&', ('state', '=', 'pending'), ('create_date', '>=', self._stale_limit())])

    @api.model
    def _cron_expire_stale(self):
        """Tâche planifiée : les demandes interrompues passent en échec (journal exact)."""
        stale = self.env['bq.ai.tone.request'].search(
            [('state', '=', 'pending'), ('create_date', '<', self._stale_limit())])
        stale.write({'state': 'failed', 'error': "interrompue"})
        return len(stale)

    @api.model
    def _quota_info(self, device):
        """Quota des classements NOUVEAUX (même forme que celui des chapitres)."""
        Chapter = self.env['bq.ai.chapter']
        daily = bq_param(self.env, 'ai_tone_daily_quota')
        used = self._today_count([('device_id', '=', device.id)]) if device else 0
        left_global = max(0, bq_param(self.env, 'ai_tone_global_cap') - self._today_count([]))
        enabled = Chapter._enabled()
        blocked = bool(device and device.blocked)
        return {
            'enabled': enabled,
            'daily': daily,
            'remaining': min(max(0, daily - used), left_global) if enabled and not blocked else 0,
            'limited': 'blocked' if blocked else ('server_quota' if enabled and not left_global else ''),
        }

    # ------------------------------------------------------------------ classement
    @api.model
    def _classify(self, device, ip_hash, ref):
        """Ton du passage ``ref`` pour cet appareil. Renvoie (enregistrement, servi du cache).

        Lève ``AiRefusal`` (référence, quota, service indisponible…).
        """
        try:
            code = ai_tone.tone_code(ref)
        except ValueError as e:
            raise AiRefusal(_("Passage invalide : un à %s versets qui existent dans la Bible.",
                              ai_tone.MAX_TONE_VERSES), 'bad_ref') from e
        cached = self.search([('code', '=', code)], limit=1)
        if cached:
            # Gratuit : ni quota ni appel, même service suspendu ou sans clé.
            self.env.cr.execute('UPDATE bq_ai_tone SET hits = hits + 1 WHERE id = %s', [cached.id])
            cached.invalidate_recordset(['hits'])
            return cached, True
        Chapter = self.env['bq.ai.chapter']
        Log = self.env['bq.ai.tone.request']
        if not Chapter._api_key():
            raise AiRefusal(_("La suggestion par l'IA n'est pas disponible sur ce serveur."), 'not_configured')
        if Chapter._suspended():
            raise AiRefusal(_("La suggestion par l'IA est suspendue pour le moment."), 'disabled')
        # Verrou sur l'appareil : deux demandes simultanées ne dépassent pas le quota.
        self.env.cr.execute('SELECT id FROM bq_ai_device WHERE id = %s FOR UPDATE', [device.id])
        if device.blocked:
            raise AiRefusal(_("Cet appareil ne peut plus demander de suggestion."), 'blocked')
        refusal = None
        if self._today_count([('device_id', '=', device.id)]) >= bq_param(self.env, 'ai_tone_daily_quota'):
            refusal = AiRefusal(_("Vous avez atteint le nombre de suggestions du jour. Revenez demain."), 'quota')
        elif ip_hash and self._today_count([('ip_hash', '=', ip_hash)]) >= bq_param(self.env, 'ai_tone_ip_daily_cap'):
            refusal = AiRefusal(_("Trop de demandes depuis ce réseau aujourd'hui."), 'network_quota')
        elif self._today_count([]) >= bq_param(self.env, 'ai_tone_global_cap'):
            refusal = AiRefusal(_("Le service a atteint sa limite du jour. Revenez demain."), 'server_quota')
        if refusal:
            # Trace sans appel ni coût : mesure le besoin au-delà du gratuit.
            Log.create({'device_id': device.id, 'ip_hash': ip_hash, 'code': code, 'state': 'refused',
                        'error': refusal.reason})
            self._keep()
            raise refusal
        # La place est réservée (« pending » compte dans le quota), puis le verrou est rendu
        # pendant l'appel : une deuxième demande du même appareil ne l'attend pas.
        log = Log.create({'device_id': device.id, 'ip_hash': ip_hash, 'code': code, 'state': 'pending'})
        device.last_seen = fields.Datetime.now()
        self._keep()
        model = Chapter._param('ai_tone_model').strip() or TONE_MODEL
        tokens = (0, 0, model)
        try:
            data, t_in, t_out, used_model = Chapter._call_claude(
                ai_tone.TONE_PROMPT, ai_tone.tone_message(code), ai_tone.TONE_SCHEMA, TONE_EFFORT,
                model=model, max_tokens=TONE_MAX_TOKENS, timeout=TONE_TIMEOUT)
            tokens = (t_in, t_out, used_model or model)
            tone = data.get('tone') if isinstance(data, dict) else None
            if tone not in ai_tone.TONES:
                raise AiCallError("ton inconnu (%r)" % (str(tone)[:40],), retry=False, usage=tokens)
        except AiCallError as e:
            tokens = e.usage if any(e.usage[:2]) else tokens
            self._fail(log, tokens, str(e))
        except Exception:  # noqa: BLE001 — le téléphone reçoit un refus net, jamais une erreur interne
            _logger.exception("Quiz Biblique : ton du passage %s non obtenu", code)
            self._fail(log, tokens, "erreur interne")
        values = {'code': code, 'tone': tone, 'model': tokens[2], 'input_tokens': tokens[0],
                  'output_tokens': tokens[1]}
        try:
            with self.env.cr.savepoint():
                record = self.browse(self.with_context(bq_ai_tone_auto=True).create(values).id)
        except Exception:  # noqa: BLE001 — classé à l'instant par une autre demande : la sienne fait foi
            record = self.search([('code', '=', code)], limit=1)
        log.write({'state': 'done', 'tone_id': record.id, 'model': tokens[2], 'input_tokens': tokens[0],
                   'output_tokens': tokens[1]})
        self._keep()
        return record, False

    @api.model
    def _fail(self, log, tokens, error):
        """L'appel n'a rien donné : rien en cache, rien de compté (le coût éventuel reste au journal)."""
        log.write({'state': 'failed', 'error': error[:200], 'model': tokens[2], 'input_tokens': tokens[0],
                   'output_tokens': tokens[1]})
        self._keep()
        raise AiRefusal(_("La suggestion par l'IA n'a pas abouti. Réessayez plus tard."), 'unavailable')

    @api.model
    def _keep(self):
        if not _testing():
            self.env.cr.commit()


class BqAiToneRequest(models.Model):
    """Demandes de classement NOUVEAU : sert au quota et au coût. ``refused`` = quota atteint (aucun coût)."""
    _name = 'bq.ai.tone.request'
    _description = "Suggestion de ton demandée"
    _order = 'id desc'

    device_id = fields.Many2one('bq.ai.device', "Appareil", required=True, index=True, ondelete='cascade')
    ip_hash = fields.Char("IP (empreinte)", index=True)
    day = fields.Date("Jour", required=True, index=True, default=fields.Date.context_today)
    state = fields.Selection([('pending', "En cours"), ('done', "Classé"), ('failed', "Échec du service"),
                              ('refused', "Quota atteint")], "État", required=True, default='pending', index=True)
    code = fields.Char("Passage (code)")
    tone_id = fields.Many2one('bq.ai.tone', "Passage classé", index=True, ondelete='set null')
    model = fields.Char("Modèle")
    input_tokens = fields.Integer("Jetons en entrée")
    output_tokens = fields.Integer("Jetons en sortie")
    cost = fields.Float("Coût estimé ($)", digits=(12, 6), compute='_compute_cost', store=True, aggregator='sum')
    error = fields.Char("Motif")

    @api.depends('model', 'input_tokens', 'output_tokens')
    def _compute_cost(self):
        for r in self:
            price = price_of(r.model)
            r.cost = (r.input_tokens * price[0] + r.output_tokens * price[1]) / 1e6 if price else 0.0
