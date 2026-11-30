"""Ton d'un passage pour le partage d'un verset en image : consigne, schéma,
analyse de la référence.

L'application propose un thème de couleurs d'après le ton du verset (hors ligne,
par mots-clés). Sur demande (« Suggestion par l'IA »), le serveur fait classer le
passage par Claude, une fois pour tous les lecteurs.

Python pur (bibliothèque standard seulement, aucun import d'Odoo) : se teste
sans serveur (voir tests_standalone.py).
"""
from __future__ import annotations

from .questions import _REF_RE, _cv_code, _parse_ref, get_bible, ref_label

#: identifiants servis à l'application (ne pas renommer : contrat de l'API)
TONES = ('peace', 'love', 'hope', 'joy', 'majesty', 'strength', 'warning', 'wisdom', 'lament', 'zeal')

TONE_LABELS = [
    ('peace', "Paix, repos, consolation"),
    ('love', "Amour, tendresse, miséricorde"),
    ('hope', "Espérance, promesse"),
    ('joy', "Joie, louange, célébration"),
    ('majesty', "Majesté, gloire, adoration"),
    ('strength', "Force, courage, victoire"),
    ('warning', "Avertissement, jugement, repentance"),
    ('wisdom', "Sagesse, enseignement, conseil"),
    ('lament', "Épreuve, larmes, détresse"),
    ('zeal', "Zèle, mission, appel à agir"),
]

MAX_TONE_VERSES = 40    # au-delà, le passage n'a plus un ton unique (et l'appel coûte plus)


def parse_tone_ref(code):
    """« B:C:V », « B:C:V1-V2 », « B:C1:V1-C2:V2 » → (livre, c1, v1, c2, v2), vérifié.

    Chaque verset doit exister, le début précéder la fin, et le passage compter
    au plus ``MAX_TONE_VERSES`` versets. Lève ValueError.
    """
    if not isinstance(code, str) or not _REF_RE.match(code.strip()):
        raise ValueError(f'Référence mal formée : {code!r}')
    b, c1, v1, c2, v2 = _parse_ref(code)
    bible = get_bible('fr')     # même versification pour Segond et King James
    if not 1 <= b <= 66:
        raise ValueError(f'Livre inconnu : {code!r}')
    for c, v in ((c1, v1), (c2, v2)):
        if not bible.has(b, c, v):
            raise ValueError(f'Verset inexistant : {code!r}')
    if (c2, v2) < (c1, v1):
        raise ValueError(f'Fin avant le début : {code!r}')
    if verse_count(b, c1, v1, c2, v2) > MAX_TONE_VERSES:
        raise ValueError(f'Passage trop long : {code!r}')
    return b, c1, v1, c2, v2


def tone_code(code):
    """Forme normalisée (clé du cache) : « 43:3:16-16 » → « 43:3:16 ». Lève ValueError."""
    return _cv_code(*parse_tone_ref(code))


def _verses(b, c1, v1, c2, v2):
    bible = get_bible('fr')
    for c in range(c1, c2 + 1):
        first = v1 if c == c1 else 1
        last = v2 if c == c2 else bible.verse_count(b, c)
        for v in range(first, last + 1):
            yield c, v


def verse_count(b, c1, v1, c2, v2):
    return sum(1 for _ in _verses(b, c1, v1, c2, v2))


def passage_text(code, lang):
    """Le passage, un verset numéroté par ligne (« 16. … », « 3:16. … » s'il couvre plusieurs chapitres)."""
    b, c1, v1, c2, v2 = parse_tone_ref(code)
    bible = get_bible(lang)
    return '\n'.join(f'{f"{c}:" if c1 != c2 else ""}{v}. {bible.text(b, c, v)}'
                     for c, v in _verses(b, c1, v1, c2, v2))


def tone_message(code):
    """Ce que lit le modèle : le texte des DEUX Bibles du serveur (jamais un texte venu du téléphone)."""
    return (f"Passage: {ref_label(code, 'en')} (French: {ref_label(code, 'fr')})\n\n"
            f"<french_louis_segond_1910>\n{passage_text(code, 'fr')}\n</french_louis_segond_1910>\n\n"
            f"<english_king_james_1769>\n{passage_text(code, 'en')}\n</english_king_james_1769>")


TONE_SCHEMA = {
    'type': 'object',
    'properties': {
        'tone': {'type': 'string', 'enum': list(TONES)},
    },
    'required': ['tone'],
    'additionalProperties': False,
}

TONE_PROMPT = """You classify the tone of a Bible passage for a Bible reading app used in French and in English. A reader wants to share the passage as an image, and the app chooses the image's colours from the passage's tone.

Readers come from every Christian tradition (Catholic, Orthodox, Protestant, Evangelical, Pentecostal and others). Judge only what the passage itself says, not how one tradition interprets or applies it.

You receive the passage in two translations: French (Louis Segond 1910) and English (King James Version 1769). They say the same thing; read both.

Choose the single dominant tone: the one a reader feels first when reading this passage on its own. When several tones are present, follow the main statement of the passage, not a passing phrase. The tones:
- peace: peace, rest, comfort, quiet trust, God's care that calms.
- love: love, tenderness, compassion, mercy, whether God's love or love between people.
- hope: hope, promise, confident waiting for what God will do.
- joy: joy, praise, thanksgiving, celebration.
- majesty: the glory, holiness and greatness of God; creation, worship, awe.
- strength: strength, courage, the fight of faith, perseverance, victory.
- warning: warning, judgment, sin, a call to repentance.
- wisdom: wisdom, teaching, practical counsel for daily life.
- lament: trial, tears, distress, grief, crying out to God, trust in the midst of suffering.
- zeal: zeal, mission, a call to act, to go, to proclaim; fire.

Answer with one tone id in the requested JSON format."""
