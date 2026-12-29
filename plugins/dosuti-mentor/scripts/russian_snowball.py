"""Russian Snowball, steps 1–4. https://snowballstem.org/algorithms/russian/stemmer.html"""
from functools import lru_cache
import re
import unicodedata

VOWEL = re.compile('[аеиоуыэюя]')
REGION = re.compile('[аеиоуыэюя][^аеиоуыэюя]')


def endings(free, conditional=''):
    # Group 1 requires а/я *inside RV*. Choose the longest before checking.
    return sorted([(x,False) for x in free.split()] + [(x,True) for x in conditional.split()],
                  key=lambda p: -len(p[0]))


GERUND = endings('ив ивши ившись ыв ывши ывшись', 'в вши вшись')
ADJECTIVE = endings('ее ие ые ое ими ыми ей ий ый ой ем им ым ом его ого ему ому их ых ую юю ая яя ою ею')
PARTICIPLE = endings('ивш ывш ующ', 'ем нн вш ющ щ')
VERB = endings('ила ыла ена ейте уйте ите или ыли ей уй ил ыл им ым ен ило ыло ено ят ует уют ит ыт ены ить ыть ишь ую ю',
               'ла на ете йте ли й л ем н ло но ет ют ны ть ешь нно')
NOUN = endings('а ев ов ие ье е иями ями ами еи ии и ией ей ой ий й иям ям ием ем ам ом о у ах иях ях ы ь ию ью ю ия ья я')
REFLEXIVE = endings('ся сь')
DERIVATION = endings('ость ост')
SUPERLATIVE = endings('ейше ейш')


def stem(token):
    word = unicodedata.normalize('NFC',token).lower().replace('ё','е')
    if not re.fullmatch('[а-я]+',word) or len(word)>128:
        return token
    return _stem(word)


@lru_cache(maxsize=4096)
def _stem(word):
    vowel = VOWEL.search(word)
    if not vowel:
        return word
    rv = vowel.end()
    r1 = REGION.search(word)
    second = REGION.search(word,r1.end()) if r1 else None
    r2 = second.end() if second else len(word)

    def cut(group, region=rv):
        nonlocal word
        for suffix, conditional in group:
            if word.endswith(suffix,region):
                pos = len(word)-len(suffix)
                if conditional and (pos<=rv or word[pos-1] not in 'ая'):
                    return False
                word = word[:pos]
                return True
        return False

    if not cut(GERUND):
        cut(REFLEXIVE)
        if cut(ADJECTIVE):
            cut(PARTICIPLE)
        elif not cut(VERB):
            cut(NOUN)
    if word.endswith('и',rv):
        word = word[:-1]
    cut(DERIVATION,r2)
    if cut(SUPERLATIVE) or not word.endswith('ь',rv):
        if word.endswith('нн',rv):
            word = word[:-1]
    else:
        word = word[:-1]
    return word
