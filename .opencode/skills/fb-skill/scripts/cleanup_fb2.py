#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
«Генеральная уборка» — Python-порт FBE-скрипта 0001_Генеральная уборка.js (v2.2).

Прогоняет типографские правила по каждому абзацу (<p>), стиху (<v>),
подзаголовку (<subtitle>), автору текста (<text-author>) и ячейкам таблиц
(<th>/<td>) в теле книги, а также в аннотации и истории документа.

Порт сохраняет логику оригинала:
  - работа ведётся над «инлайновой» разметкой абзаца, где <emphasis>/<strong>
    представлены как <EM>/<STRONG> (как в FBE innerHTML);
  - все прочие инлайновые элементы (ссылки <a>, <sub>, <sup>, <code>,
    <strikethrough>, <style>, <image>) выносятся в плейсхолдеры и не трогаются;
  - неразрывный пробел — реальный символ U+00A0;
  - правила по сноскам/кавычкам (в оригинале закомментированы) не применяются.

Использование:
  python fb2_cleanup.py файл.fb2 [файл2.fb2|dir|*.zip ...] [-o OUTDIR] [--inplace] [-q]

Без -o/-inplace результат пишется рядом как <имя>.clean.fb2.
Поддерживаются .fb2 и .zip/.fb2.zip (берётся первый .fb2 в архиве).
"""
import os, sys, re, copy, argparse, zipfile, io, tempfile

from lxml import etree

FB = "http://www.gribuser.ru/xml/fictionbook/2.0"
XLINK = "http://www.w3.org/1999/xlink"
def q(t): return "{%s}%s" % (FB, t)

NB = " "                      # неразрывный пробел (nbspChar == nbspEntity)

# инлайновые «жирный/курсив» — как в FBE
S = "<EM>|<STRONG>|<EM><STRONG>|<STRONG><EM>"
F = "</EM>|</STRONG>|</EM></STRONG>|</STRONG></EM>"
A = S + "|" + F

# элементы с инлайновым текстом, которые FBE отдаёт как <P>
TEXT_TAGS = {"p", "v", "subtitle", "text-author", "th", "td"}

# ------------------------------------------------------------------ #
#  Замена в стиле JS: "$1", "$10" -> группа или "" (для None-групп)   #
# ------------------------------------------------------------------ #
def make_repl(template):
    def repl(m):
        out = []
        i = 0
        n = len(template)
        while i < n:
            c = template[i]
            if c == "$" and i + 1 < n and template[i + 1].isdigit():
                j = i + 1
                num = template[j]; j += 1
                if j < n and template[j].isdigit():
                    two = num + template[j]
                    if int(two) <= m.re.groups:
                        num = two; j += 1
                out.append(m.group(int(num)) or "")
                i = j
            else:
                out.append(c); i += 1
        return "".join(out)
    return repl

# короткие помощники для сборки шаблонов
def G(x): return "(" + x + ")"
WS = "(\\s|" + NB + ")"            # одна группа: пробел или nbsp

I = re.I

# ------------------------------------------------------------------ #
#  Список правил в порядке применения (как в HandleP)                 #
#  элемент: (compiled_regex, template, count_key, guard)             #
#  guard(cn) -> bool ; cn — «класс» абзаца ('', 'title', 'stanza', 'code')
# ------------------------------------------------------------------ #
def build_rules():
    R = []
    def add(pattern, template, flags=0, key=None, guard=None):
        R.append((re.compile(pattern, flags), template, key, guard))

    # re01 — неразрывный пробел -> обычный (в определённом контексте)
    add(r"([А-Яа-яa-zё—](" + A + r"){0,1}[\?!\.,:]{0,1})" + NB + r"((" + S + r"){0,1}[а-яa-zё])([^\.])",
        "$1 $3$5", 0, "c01")
    # re30 — удаление точки между строчными после пробела (защита url)
    add(r"([а-яё])\s\.([а-яё])", "$1 $2", 0, "c30")
    # re86 — !… -> !..
    add(r"!…", "!..", 0)
    # re02 — оторванная точка после точки/запятой
    add(r"(\.|,) (\.)", "$1 ", I)
    # re03 — пробел перед закрывающими
    add(r"(\s|" + NB + r")([\.,\;\:!\?\)\]»])", "$2", 0, "c03")
    # re04 — пробел после открывающих
    add(r"([«\(\[„])(\s|" + NB + r")", "$1", I, "c04")
    # re05 — пробел перед кавычкой, за которой знак препинания
    add(r"([A-Za-z0-9_А-яЁё!\?\+\.”])(\s|" + NB + r")(\")([:;,\.\?!])", "$1$3$4", I)
    # re06 — троеточие -> многоточие
    add(r"(\.\.\.|,\.\.|\.,\.|\.\.,)", "…", I, "c06")
    # re07 — короткое тире -> длинное (между не-цифрами)
    add(r"([^0123456789])–([^0123456789])", "$1—$2", I)
    # re08 — лидирующее тире в диалогах + мусорная точка
    # (в финальный класс добавлены типографские «лапки» “ ” — оригинал их не учитывал,
    #  из-за чего реплики диалога вида «– “Слово”…» оставались с дефисным тире)
    add(r"^(" + S + r"){0,1}([«\"“]){0,1}[-–—~]{1,2}(" + S + r"){0,1}(\s|" + NB + r"){0,1}\.{0,1}(" + S + r"){0,1}([A-Za-z0-9_А-яЁё«\"„“”\(\?!…])",
        "$1$2—" + NB + "$3$5$6", I, "c08")
    # re09 — нормализация одиночных курсивных знаков препинания
    add(r"(" + S + r")([\s,\.\-–—;!\?:/~])(\s|" + NB + r"){0,1}(" + F + r")", "$2$3", I, "c09")
    # re09a — денормализация одиночных знаков
    add(r"(" + S + r")((\s|" + NB + r"){0,1}[\s\-–—](\s|" + NB + r"){0,1})(" + F + r")", "$2", I, "c09")
    # re10 — стыки эмфазиса/стронга
    add(r"</EM>(\s|" + NB + r"){0,1}<EM>|</STRONG>(\s|" + NB + r"){0,1}<STRONG>", "$1", I, "c10")
    # re11 — т. д., т. п. и пр.
    add(r"([^\.а-яё])([Тт])\.\s{0,1}([д|п|е|к|о|н|ч])\.", "$1$2." + NB + "$3.", 0, "c11")
    # re12 — н. э.
    add(r"(н)\.\s{0,1}(э)\.", "$1." + NB + "$2.", 0)
    # re13 — тире после препинаний
    add(r"([a-zа-яё\"“»\)\? ])(\s|" + NB + r"){0,1}(" + A + r"){0,1}([,!\?…])(\s|" + NB + r"){0,1}(" + A + r"){0,1}-{1,2}(" + A + r"){0,1}(\s|" + NB + r"){0,1}(" + S + r"){0,1}(.[^.])",
        "$1$4$3$6" + NB + "— $7$9$10", I, "c13")
    # re13a — тире после (!..)/(?..)
    add(r"([!\?]\.\.)(" + A + r"){0,1}(\s|" + NB + r"){0,1}([\-–—]){1,2}(" + A + r"){0,1}(\s|" + NB + r"){0,1}(" + A + r"){0,1}(.[^.])",
        "$1$2$5" + NB + "— $7$8", I)
    # re13b — тире после !").-
    add(r"([!\?]\")(" + A + r"){0,1}(\s|" + NB + r"){0,1}([\-–—]){1,2}(" + A + r"){0,1}(\s|" + NB + r"){0,1}(" + A + r"){0,1}(.[^.])",
        "$1$2$5" + NB + "— $7$8", I)
    # re13c — тире после !?)
    add(r"([!\?\)])(" + A + r"){0,1}(\s|" + NB + r"){0,1}([\-–—]){1,2}(" + A + r"){0,1}(\s|" + NB + r"){0,1}(" + A + r"){0,1}([А-яё])",
        "$1$2$5" + NB + "— $7$8", I)
    # re14 — дефис -> тире не после препинаний
    add(r"([^\.,!\?…])(\s|" + NB + r")(" + A + r"){0,1}[-–]{1,2}(\s|" + NB + r"){0,1}(" + A + r"){0,1}(\s|" + NB + r"){0,1}([^\d<])",
        "$1$3 — $5$7", I, "c14")
    # re14a — дефис -> тире после !..-
    add(r"(!\.\.)(" + A + r"){0,1}(\s|" + NB + r"){0,1}[-–]{1,2}(" + A + r"){0,1}(" + S + r"){0,1}(\s|" + NB + r"){0,1}(" + S + r"){0,1}([^\d<])",
        "$1$2$4 — $5$7$8", I, "c14")
    # re14b — после букв и точки, с пробелом
    add(r"([а-яё])(\.)(" + A + r"){0,1}(\s|" + NB + r")[-–]{1,2}(" + A + r"){0,1}(" + S + r"){0,1}(\s|" + NB + r"){0,1}(" + S + r"){0,1}([^\d<])",
        "$1$2$3" + NB + "— $5$6$8$9", 0, "c14")
    # re14c — после букв и точки перед буквой без точки
    add(r"([а-яё])(\.)(" + A + r"){0,1}[-–]{1,2}(" + A + r"){0,1}(" + S + r"){0,1}(\s|" + NB + r"){0,1}(" + S + r"){0,1}([А-яЁё][^\.])",
        "$1$2$3" + NB + "— $4$5$7$8", 0)
    # re16 — дубли препинаний
    add(r",[\.,:;]", ",", I)
    # re19 — конечные дефисы -> тире ТОЛЬКО в стихах
    add(r"(\s|" + NB + r"){0,1}([\-–]){1,2}(\s|" + NB + r"){0,1}(</((EM)|(STRONG))>){0,1}$",
        NB + "—$4", I, None, lambda cn: cn == "stanza")
    # re20 — сдвоенные тире
    add(r"([\-–—])(\s|" + NB + r"){0,1}([\-–—])", "$1", I)
    # re21 — запятая после !/?
    add(r"([!\?]),", "$1", I)
    # re22 — градусы °′″
    add(r"([0-9]{1,2})°\s{0,1}([0-9]{1,2})'\s{0,1}([0-9]{1,2})\"", "$1°$2′$3″", I)
    # re23 — градусы °′
    add(r"([0-9]{1,2})°\s{0,1}([0-9]{1,2})'", "$1°$2′", I)
    # re24 — сдвоенные <EM>
    add(r"<EM><EM>", "<EM>", I)
    # re25 — сдвоенные </EM>
    add(r"</EM></EM>", "</EM>", I)
    # re26 — пробел перед тире после букв+двоеточие
    add(r"([A-zА-яЁё\)»:])(" + F + r"){0,1}:(" + A + r"){0,1}—(\s|" + NB + r"){0,1}", "$1$2 — ", I, "c26")
    # re27 — пробел после двоеточия
    add(r"([A-zА-яЁё»])(" + A + r"){0,1}:(" + A + r"){0,1}([A-zА-яЁё„\"][^_\d])", "$1$2: $3$4", I, "c26")
    # re28 — точка в начале строки
    add(r"^\.(\s|" + NB + r"){0,1}([A-Za-z0-9_А-яЁё«\"„\(\?!…])", "$2", I)
    # re29 — тире вместо дефиса после точки перед Прописной
    add(r"(\.)(" + A + r"){0,1}(\s|" + NB + r"){0,1}(" + A + r"){0,1}\-(" + A + r"){0,1}(\s|" + NB + r")(" + S + r"){0,1}([«„\"“]{0,1}[А-ЯЁ])",
        "$1$2$4" + NB + "— $5$7$8", 0, "c29")
    # re31 — точка/запятая после запятой/точки между строчными
    add(r"([^\.][^" + NB + r"][А-яЁё»\)])(" + A + r"){0,1}([,\.])(" + A + r"){0,1}([\.,]){0,1}([a-zа-яё][^\.])",
        "$1$2$4$3 $6", 0)
    # re31a
    add(r"([^\.][^" + NB + r"][а-яё»\)])(" + A + r"){0,1}([,\.])(" + A + r"){0,1}([\.,]){0,1}([А-яЁё][^\.])",
        "$1$2$4$3 $6", 0)
    # re32 — пробел после закрывающих кавычек
    add(r"([a-zа-яё])([\?!]){0,1}(" + F + r"){0,1}(»|“|\")(" + A + r"){0,1}([a-zа-яё])", "$1$2$3$4 $5$6", I, "c26")
    # re33 — `` -> »
    add(r"``", "»", 0)
    # re34 — пробел перед открывающими «
    add(r"([А-яЁёA-z:,\.])«([А-яЁёA-z])", "$1 «$2", 0)
    # re35 — пробел перед Прописной после строчной с точкой
    add(r"([а-яё])([\.\?!])(" + A + r"){0,1}([А-ЯЁA-Z])", "$1$2$3 $4", 0)
    # re36 — кавычки в начале строки
    add(r"^(" + S + r"){0,1}(.){0,1}»", "$1«", 0)
    # re39 — две точки после слова -> многоточие
    add(r"([а-яё])\.\. ", "$1… ", I)
    # re45 — один пробел вокруг </emphasis>
    add(r"(\s|" + NB + r")(" + A + r")(\s|" + NB + r")", "$1$2", I)
    # re48 — один пробел вокруг <emphasis>
    add(r"(\s|" + NB + r")(" + S + r")(\s|" + NB + r")", "$2$3", I)
    # re50 — пронумерованный/литерный список
    add(r"^((" + S + r"){0,1}[«\"]{0,1}(\d{1,3}|[a-zа-я])[\.\)](" + A + r"){0,1})[\s| ]{0,1}((" + S + r"){0,1}[А-яA-z—…\"«])",
        "$1" + NB + "$5", 0, "c50")
    # re50a — Ст. 15
    add(r"^((" + S + r"){0,1}([«\"]){0,1}(Ст)\.)(\s|" + NB + r"){0,1}(\d{1,4})\.\s", "$1" + NB + "$6." + NB, 0, "c50")
    # re50b — маркер •
    add(r"^(" + S + r"){0,1}(•)\s", "$1$2" + NB, 0, "c50")
    # re51 — номера страниц через запятую
    add(r"(с|р|т|v|p)\.(\s|" + NB + r"){0,1}(\d{1,4}),(\d{1,4})", "$1." + NB + "$3, $4", I, "c51")
    # re52 — номера страниц с интервалом
    add(r" (с|р|т|v|p)\.(\s|" + NB + r"){0,1}(\d{1,4})-(\d{1,4})", " $1." + NB + "$3–$4", I, "c51")
    # re53 — размерности
    add(r"([^\-][IVX\d])(\s{0,1})(" + S + r"){0,1}(([ч|м|г|т|%])|(кг|см|км|гг|вв|в\.|мг|мл|вт|га)|(тыс|млн|час|мин|сек|чел|мкг|квт|руб|коп|экз)|(ккал|град|млрд))(\.{0,1})([^а-яA-Za-z0-9_])",
        "$1" + NB + "$3$4$9$10", 0, "c53")
    # re54 — № § + цифра
    add(r"([№§]) {0,1}(\d)", "$1" + NB + "$2", I)
    # re55 — длинное тире после препинаний
    add(r"([a-zа-яё\"“»\)\? ])(" + A + r"){0,1}([,!\?…\.\"]+)(" + A + r"){0,1}\s{0,1}—{1,2}(\s|" + NB + r"){0,1}(.[^.])",
        "$1$2$3$4" + NB + "— $6", I, "c55")
    # re55a — тире после препинаний и nbsp
    add(r"([a-zа-яё\"“»\)\? ])(" + A + r"){0,1}([,!\?…\.]+)(" + A + r"){0,1}(" + NB + r")—{1,2}(.[^.])",
        "$1$2$3$4" + NB + "— $6", I)
    # re55b — тире после букв и nbsp
    add(r"([a-zа-яё\"“»])(" + A + r"){0,1}(" + NB + r")—{1,2}(.[^.])", "$1$2 — $4", I)
    # re56 — стыки эмфазиса через препинание
    add(r"</EM>((\s|" + NB + r"){0,1}[–—\.,;:!\?]{0,1}(\s|" + NB + r"){0,1})<EM>", "$1", I, "c10")
    # re57 — тире после точки перед «
    add(r"(\.)(\s|" + NB + r"){0,1}\-(" + A + r"){0,1}(\s|" + NB + r"){0,1}(" + S + r"){0,1}([«„\"])",
        "$1$3" + NB + "— $5$6", 0, "c55")
    # re58 — пробел после тире между букв
    add(r"([A-zА-яЁё\)\"»])(" + F + r"){0,1}(\s|" + NB + r")(" + F + r"){0,1}—(" + F + r"){0,1}(" + S + r"){0,1}([A-zА-яЁё\(«])",
        "$1$2$4 — $5$6$7", I, "c26")
    # re59 — пробелы вокруг тире между буквами
    add(r"([A-zА-яЁё\)\"»])—([A-zА-яЁё\(«])", "$1 — $2", I)
    # re60 — интервал дат (4 цифры)
    add(r"([^\-0-9№NA-Za-z0-9_А-я\)\/])(\d{4})(\s|" + NB + r"){0,1}[-–—]{1,2}(\s|" + NB + r"){0,1}(\d{4})([^a-zа-я0-9\-])",
        "$1$2–$5$6", I)
    # re60a — интервал дат в отдельной строке
    add(r"^(\d{4})(\s|" + NB + r"){0,1}[-–—]{1,2}(\s|" + NB + r"){0,1}(\d{4})", "$1–$4", I)
    # re61 — интервал дат в начале абзаца
    add(r"^(\d{4})(\s|" + NB + r"){0,1}[-–—]{1,2}(\s|" + NB + r"){0,1}(\d{4})([^a-zа-я0-9\-])", "$1–$4$5", I)
    # re62 — интервал (3 цифры)
    add(r"([^\-0-9№NA-Za-z0-9_А-я\)\/])(\d{3})(\s|" + NB + r"){0,1}[-–—]{1,2}(\s|" + NB + r"){0,1}(\d{3})([^a-zа-я0-9\-])",
        "$1$2–$5$6", I)
    # re63 — интервал (2 цифры)
    add(r"([^\-0-9№NA-Za-z0-9_А-я\)\/])(\d{2})(\s|" + NB + r"){0,1}[-–—]{1,2}(\s|" + NB + r"){0,1}(\d{2})([^a-zа-я0-9\-])",
        "$1$2–$5$6", I)
    # re64 — интервал (1 цифра)
    add(r"([^\-0-9№NA-Za-z0-9_А-я\)\/])(\d)(\s|" + NB + r"){0,1}[-–—]{1,2}(\s|" + NB + r"){0,1}(\d)([^a-zа-я0-9\-])",
        "$1$2–$5$6", I)
    # re65 — знак градуса 12o34
    add(r"(\d{1,2})([oо])(\d{1,2})", "$1°$3", 0)
    # re67 — градус Цельсия
    # (голый '0' убран из класса «градусов»: иначе съедается цифра в номерах/моделях,
    #  напр. «МК5000С» -> «МК500 °C». Отклонение от оригинала ради сохранности текста.)
    add(r"(\d)(\s|" + NB + r"){0,1}[oо°](\s){0,1}[CС]([^A-zА-яЁё]){0,1}", "$1" + NB + "°C$4", 0)
    # re68 — даты по-римски
    add(r"([IVXLC])(\s|" + NB + r"){0,1}[\-–—](\s|" + NB + r"){0,1}([IVXLC])", "$1–$4", 0)
    # re69 — знак №
    add(r"N[oо°](\s|" + NB + r"){0,1}(\d+)", "№" + NB + "$2", 0)
    # re70 — Рис. N
    add(r"(рис)\.\s{0,1}(\d+)", "$1." + NB + "$2", I)
    # re80 — лишние пробелы (кроме кода и стихов)
    add(r"(\s|" + NB + r"){2,}", "$1", 0, None, lambda cn: cn not in ("code", "stanza"))
    # re81 — конечные пробелы строки
    add(r"(\s|" + NB + r")+(" + A + r"){0,1}$", "", I, "c81")
    # re82 — начальные пробелы строки (кроме стихов)
    add(r"^(" + S + r"){0,1}(\s|" + NB + r")+", "$1", I, "c82", lambda cn: cn != "stanza")
    # re83 — мягкий перенос
    add(r"(­|&shy;)", "", I, "c83")
    # re85 — пропущенный пробел после строчной+запятой/точки с запятой
    add(r"([а-яё0-9])([,;])([а-яё]{3,})", "$1$2 $3", 0, "c26")
    # re91 — мусор
    add(r"■", "", 0)
    add(r"\.;\.$", ".", 0)
    add(r"^([^•]+)•", "$1", 0)
    add(r"■", "", 0)
    return R

RULES = build_rules()

# re84 (удаление конечной точки в заголовках) + исключения — отдельно
RE84 = re.compile(r"\.(" + F + r"){0,1}$", 0)
RE84EX = re.compile(r"(([0-9](\s|" + NB + r")г{1,2})|([IVX](\s|" + NB + r")в{1,2})|(\-мл))\.(" + F + r"){0,1}$", 0)
# re90 — мусорные идентификаторы
RE90 = re.compile(r"AutBody_")

# ------------------------------------------------------------------ #
#  Сериализация инлайна абзаца -> строка FBE-вида и обратно           #
# ------------------------------------------------------------------ #
def _esc(t):
    if not t:
        return ""
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def serialize_inline(el):
    """Вернёт (строка, список_плейсхолдеров)."""
    phs = []
    def ser(node):
        out = [_esc(node.text)]
        for ch in node:
            tag = etree.QName(ch).localname
            if tag == "emphasis":
                out.append("<EM>" + ser(ch) + "</EM>")
            elif tag == "strong":
                out.append("<STRONG>" + ser(ch) + "</STRONG>")
            else:
                idx = len(phs)
                cp = copy.deepcopy(ch)
                cp.tail = None
                phs.append(cp)
                out.append('<PH n="%d"/>' % idx)
            out.append(_esc(ch.tail))
        return "".join(out)
    return ser(el), phs

def deserialize_inline(el, s, phs):
    """Разобрать строку обратно в содержимое el. True при успехе."""
    s2 = (s.replace("<EM>", "<emphasis>").replace("</EM>", "</emphasis>")
            .replace("<STRONG>", "<strong>").replace("</STRONG>", "</strong>"))
    wrapper = '<root xmlns="%s" xmlns:l="%s">%s</root>' % (FB, XLINK, s2)
    try:
        frag = etree.fromstring(wrapper.encode("utf-8"))
    except etree.XMLSyntaxError:
        return False
    # вернуть плейсхолдеры на место
    for ph in list(frag.iter(q("PH"))):
        idx = int(ph.get("n"))
        real = copy.deepcopy(phs[idx])
        real.tail = ph.tail
        parent = ph.getparent()
        parent.replace(ph, real)
    # перенести содержимое во el (атрибуты сохраняем)
    for c in list(el):
        el.remove(c)
    el.text = frag.text
    for c in list(frag):
        el.append(c)
    return True

# ------------------------------------------------------------------ #
#  Обработка одного текстового элемента                               #
# ------------------------------------------------------------------ #
def classname(el):
    tag = etree.QName(el).localname
    if tag == "v":
        return "stanza"
    p = el.getparent()
    pl = etree.QName(p).localname if p is not None else ""
    if pl == "title":
        return "title"
    if pl == "stanza":
        return "stanza"
    if pl == "code":
        return "code"
    return ""

def handle_element(el, stats):
    # re90 — чистка мусорных id
    eid = el.get("id")
    if eid and RE90.search(eid):
        del el.attrib["id"]
        stats["c90"] = stats.get("c90", 0) + 1

    cn = classname(el)
    s, phs = serialize_inline(el)
    orig = s

    for rx, tmpl, key, guard in RULES:
        if guard is not None and not guard(cn):
            continue
        if rx.search(s):
            s = rx.sub(make_repl(tmpl), s)
            if key:
                stats[key] = stats.get(key, 0) + 1

    # re84 — конечная точка в заголовках
    if cn == "title" and RE84.search(s) and not RE84EX.search(s):
        s = RE84.sub("", s)
        stats["c84"] = stats.get("c84", 0) + 1

    if s == orig:
        return
    if not deserialize_inline(el, s, phs):
        # разбор не удался — оставляем абзац как был
        stats["_parse_fail"] = stats.get("_parse_fail", 0) + 1

# ------------------------------------------------------------------ #
#  Обработка файла                                                    #
# ------------------------------------------------------------------ #
def read_fb2(path):
    """Вернёт (bytes_xml). Поддержка .zip/.fb2.zip."""
    if path.lower().endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".fb2")]
            if not names:
                raise SystemExit("В архиве нет .fb2: " + path)
            if len(names) > 1:
                sys.stderr.write("  ! в архиве несколько fb2, беру первый: %s\n" % names[0])
            return z.read(names[0])
    with open(path, "rb") as f:
        return f.read()

def write_atomic(tree, outpath):
    """Записать дерево в outpath атомарно: temp рядом с целью + os.replace."""
    outdir = os.path.dirname(os.path.abspath(outpath))
    fd, tmp = tempfile.mkstemp(prefix=".fb2_", suffix=".tmp", dir=outdir)
    os.close(fd)
    try:
        tree.write(tmp, encoding="utf-8", xml_declaration=True)
        os.replace(tmp, outpath)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

def process_file(path, outpath):
    data = read_fb2(path)
    parser = etree.XMLParser(remove_blank_text=False, resolve_entities=False, huge_tree=True)
    root = etree.fromstring(data, parser)
    tree = root.getroottree()

    stats = {}
    # ВАЖНО: сначала собираем список целевых элементов, и только потом обрабатываем.
    # handle_element перестраивает содержимое абзаца (например, при восстановлении
    # сноски-плейсхолдера), а модификация дерева во время «живой» итерации root.iter()
    # срывает итератор — из-за этого раньше обработка останавливалась на первом же
    # абзаце со сноской.
    targets = [el for el in root.iter()
               if isinstance(el.tag, str) and etree.QName(el).localname in TEXT_TAGS]
    for el in targets:
        handle_element(el, stats)

    write_atomic(tree, outpath)
    return stats

STAT_LABELS = [
    ("c01", "неразрывный пробел на обычный"),
    ("c03", "пробел перед закрывающими"),
    ("c04", "пробел после открывающих"),
    ("c06", "троеточие на многоточие"),
    ("c08", "лидирующее тире в диалогах"),
    ("c09", "курсивные знаки препинания"),
    ("c10", "стык эмфазисов"),
    ("c11", "т. д. / т. п."),
    ("c13", "дефис после знаков препинания"),
    ("c14", "замена дефисов на тире"),
    ("c26", "пропущенный пробел"),
    ("c29", "тире вместо дефиса после точки"),
    ("c30", "точки в строчных после пробела"),
    ("c50", "пронумерованный список"),
    ("c51", "номера страниц"),
    ("c53", "размерности"),
    ("c55", "тире после препинаний"),
    ("c81", "конечный пробел параграфа"),
    ("c82", "начальный пробел абзаца"),
    ("c83", "мягкие переносы"),
    ("c84", "конечные точки в заголовках"),
    ("c90", "лишние идентификаторы"),
]

def print_stats(name, stats):
    print("=== %s ===" % name)
    any_ = False
    for k, label in STAT_LABELS:
        v = stats.get(k, 0)
        if v:
            any_ = True
            print("  • %-34s %d" % (label + ":", v))
    if stats.get("_parse_fail"):
        print("  ! абзацев не разобрано (оставлены как есть): %d" % stats["_parse_fail"])
    if not any_ and not stats.get("_parse_fail"):
        print("  (изменений нет)")

def gather_inputs(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            for fn in sorted(os.listdir(p)):
                if fn.lower().endswith((".fb2", ".fb2.zip", ".zip")):
                    out.append(os.path.join(p, fn))
        else:
            out.append(p)
    return out

def default_outpath(inp, outdir, inplace):
    base = os.path.basename(inp)
    # нормализуем расширение к .fb2
    if base.lower().endswith(".fb2.zip"):
        stem = base[:-8]
    elif base.lower().endswith(".zip"):
        stem = base[:-4]
        if stem.lower().endswith(".fb2"):
            stem = stem[:-4]
    elif base.lower().endswith(".fb2"):
        stem = base[:-4]
    else:
        stem = base
    if inplace and inp.lower().endswith(".fb2"):
        return inp
    if outdir:
        return os.path.join(outdir, stem + ".fb2")
    return os.path.join(os.path.dirname(inp) or ".", stem + ".clean.fb2")

def main():
    ap = argparse.ArgumentParser(description="«Генеральная уборка» FB2 (порт FBE-скрипта)")
    ap.add_argument("inputs", nargs="+", help=".fb2 / .zip / каталог")
    ap.add_argument("-o", "--outdir", help="каталог для результатов")
    ap.add_argument("--inplace", action="store_true", help="править .fb2 на месте")
    ap.add_argument("-q", "--quiet", action="store_true", help="без статистики")
    args = ap.parse_args()

    if args.outdir:
        os.makedirs(args.outdir, exist_ok=True)

    inputs = gather_inputs(args.inputs)
    total = {}
    for inp in inputs:
        outp = default_outpath(inp, args.outdir, args.inplace)
        stats = process_file(inp, outp)
        for k, v in stats.items():
            total[k] = total.get(k, 0) + v
        if not args.quiet:
            print_stats(os.path.basename(inp), stats)
        print("  -> %s" % outp)
    if not args.quiet and len(inputs) > 1:
        print()
        print_stats("ИТОГО по %d файлам" % len(inputs), total)

if __name__ == "__main__":
    main()
