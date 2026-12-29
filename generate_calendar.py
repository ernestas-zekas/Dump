#!/usr/bin/env python3
"""
Atliekų išvežimo grafiko generatorius (adresas paduodamas per Secrets).

Nuskaito UAB "Nemenčinės komunalininkas" puslapį, randa naujausius
pakuočių / stiklo / buitinių atliekų grafikus, ištraukia datas jūsų
adresui ir sugeneruoja .ics failą kalendoriaus prenumeratai.

Dokumentų formatai skiriasi (ir laikui bėgant keičiasi iš PDF į XLSX),
todėl yra atskiros ištraukimo funkcijos:

  * parse_pakuotes_pdf  - PDF, kur adreso bloke yra jūsų gatvė ir eilutė
                          "Pakuotė 10 d. 11 d. 9 d." (po vieną dieną 3 mėn.).
  * parse_stiklas_pdf   - PDF, kur gyvenvietės grupė "(išskyrus kai kurias gatves)"
                          turi VIENĄ dieną per ketvirtį; kuriam mėnesiui ji
                          priklauso, nustatoma pagal skaičiaus x-poziciją
                          lentelėje (Liepa / Rugpjūtis / Rugsėjis stulpeliai).
  * parse_xlsx          - XLSX (bet kuri rūšis; nuo 2027 m. visos trys), kur
                          datos surašytos tekstu ("8d., 22d.,"), mėnesiai -
                          stulpeliuose, eilutė - kiekvienam namui.

SVARBU: jei scriptas negali rasti jūsų gatvės duomenų patikimai, jis
NEPARAŠO klaidingų datų į kalendorių, tik įrašo įspėjimą į warnings.log.

Paleidimas: python3 generate_calendar.py
Reikalavimai: pip install requests pdfplumber openpyxl icalendar
"""

import re
import io
import os
import sys
import datetime
from collections import defaultdict
from urllib.parse import unquote

import requests
import pdfplumber
import openpyxl
from icalendar import Calendar, Event, Alarm

BASE_URL = "https://www.nemenkom.lt/buitiniu-ir-pakuociu-atlieku-surinkimo-grafikas/"

# Adresas NELAIKOMAS kode (repo viešas). Jis paduodamas per aplinkos kintamuosius,
# kurie GitHub Actions'e ateina iš užšifruotų Secrets (ADDR_VILLAGE, ADDR_STREET).
# Lokaliai testuojant: ADDR_VILLAGE=... ADDR_STREET=... python3 generate_calendar.py
VILLAGE = os.environ.get("ADDR_VILLAGE", "").strip()  # pvz. gyvenvietės fragmentas
STREET = os.environ.get("ADDR_STREET", "").strip()    # pvz. gatvės pavadinimas

MONTH_NAMES = {
    "sausio": 1, "sausis": 1, "vasario": 2, "vasaris": 2, "kovo": 3, "kovas": 3,
    "balandžio": 4, "balandis": 4, "gegužės": 5, "gegužis": 5, "gegužė": 5, "birželio": 6, "birželis": 6,
    "liepos": 7, "liepa": 7, "rugpjūčio": 8, "rugpjūtis": 8, "rugsėjo": 9, "rugsėjis": 9,
    "spalio": 10, "spalis": 10, "lapkričio": 11, "lapkritis": 11, "gruodžio": 12, "gruodis": 12,
}

# Mėnesių kilmininkas (genitive) pavadinimui "... rytoj vasario 18"
MONTH_GENITIVE = {
    1: "sausio", 2: "vasario", 3: "kovo", 4: "balandžio", 5: "gegužės", 6: "birželio",
    7: "liepos", 8: "rugpjūčio", 9: "rugsėjo", 10: "spalio", 11: "lapkričio", 12: "gruodžio",
}

# Kada dieną prieš išvežimą turi suveikti priminimas (vakare, kai reikia
# išnešti konteinerį). 18 = 18:00 vietos laiku priminimo dieną.
REMINDER_HOUR = 18

# WARNINGS - detalūs pranešimai (viskas rašoma į warnings.log).
# PROBLEMS - trumpi realių problemų žymekliai; jei netuščias, skriptas baigiasi
#            klaidos kodu (exit 1) -> GitHub Actions parausta -> ateina el. laiškas.
# NOTES    - informacinės pastabos (pvz. stiklo datos parinkimas pagal poziciją),
#            NElaikoma klaida.
WARNINGS = []
PROBLEMS = []
NOTES = []


def log_warning(msg):
    WARNINGS.append(msg)
    print(f"[ĮSPĖJIMAS] {msg}", file=sys.stderr)


def log_problem(category, msg):
    PROBLEMS.append(category)
    WARNINGS.append(f"PROBLEMA [{category}]: {msg}")
    print(f"[PROBLEMA] {category}: {msg}", file=sys.stderr)


def log_note(msg):
    NOTES.append(msg)
    print(f"[INFO] {msg}", file=sys.stderr)


# --------------------------------------------------------------------------
# Puslapio nuskaitymas
# --------------------------------------------------------------------------

def _newness(href):
    """Naujumo įvertis iš failo pavadinimo: (metai, vėliausias mėnuo).

    Pvz. „2026 m. liepos, rugpjūčio, rugsėjo mėn." -> (2026, 9).
    Jei puslapyje kabo keli to paties tipo failai (senas + naujas), imamas
    didžiausias įvertis. Nepavykus nustatyti - (0, 0), tad tinkamai pavadintas
    failas visada laimi prieš bevardį.
    """
    name = unquote(href).lower()
    ym = re.search(r'(20\d{2})', name)
    year = int(ym.group(1)) if ym else 0
    months = [MONTH_NAMES[w] for w in re.findall(r'[a-ząčęėįšųūž]+', name) if w in MONTH_NAMES]
    return (year, max(months) if months else 0)


def find_current_links():
    """Scrape the schedule page for the 3 current document links.

    Iš visų .pdf/.xlsx nuorodų kiekvienai rūšiai parenkama NAUJAUSIA (pagal
    pavadinime esančius metus/mėnesį), o ne pirma pasitaikiusi HTML'e.
    """
    resp = requests.get(BASE_URL, timeout=30)
    resp.raise_for_status()
    html = resp.text

    all_hrefs = re.findall(r'href="([^"]+\.(?:pdf|xlsx))"', html, re.IGNORECASE)

    def pick(keyword, exclude=None):
        cands = [
            h for h in all_hrefs
            if keyword.lower() in unquote(h).lower()
            and (exclude is None or exclude.lower() not in unquote(h).lower())
        ]
        # naujausias; jei įverčio nustatyti nepavyko, max lieka ties pirmu kandidatu
        return max(cands, key=_newness) if cands else None

    links = {}
    # (label, keyword, exclude): stiklo faile taip pat yra žodis „pakuočių",
    # todėl pakuotėms atmetame nuorodas, kuriose yra „Stiklo".
    for label, keyword, exclude in [
        ("pakuotes", "Pakuo", "Stiklo"),
        ("stiklas", "Stiklo", None),
        ("buitines", "Buitini", None),
    ]:
        href = pick(keyword, exclude)
        if href:
            links[label] = href
        else:
            log_warning(f"Nepavyko rasti '{keyword}' nuorodos puslapyje - patikrinkite rankiniu būdu: {BASE_URL}")
    return links


def download(url):
    resp = requests.get(url, timeout=60)
    resp.raise_for_status()
    return resp.content


def extract_pdf_text(content):
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


# --------------------------------------------------------------------------
# 1) PAKUOTĖS (PDF): adreso bloke yra jūsų gatvė, eilutė "Pakuotė N d. N d. N d."
# --------------------------------------------------------------------------

def parse_pakuotes_pdf(content, kind_label="Pakuotės"):
    """Grąžina [(month_num, day), ...] arba None."""
    text = extract_pdf_text(content)

    header = re.search(r'Atliekos\s+(\w+)\s+(\w+)\s+(\w+)', text)
    if not header:
        log_warning(f"{kind_label}: nerasta antraštė su mėnesiais - PDF formatas pasikeitė.")
        return None
    months = []
    for w in header.groups():
        num = MONTH_NAMES.get(w.lower())
        if not num:
            log_warning(f"{kind_label}: nežinomas mėnuo antraštėje: '{w}'.")
            return None
        months.append(num)

    # "Pakuotė N d. N d. N d." eilutė yra tame pačiame adreso bloke kaip
    # jūsų gatve. Grupės eina viena po kitos, todėl teisinga eilutė yra
    # ARČIAUSIA prie jūsų gatvės (skaičiuojant simbolių atstumą) - ją ir imame.
    # Taip veikia nepriklausomai nuo to, ar skaičiai stovi prieš ar po gatvės,
    # ir nesugriūva pasikeitus mėnesiams (mėnesiai imami iš antraštės).
    day_pat = re.compile(
        r'Pakuot[ėe]\s+(\d{1,2})\s*d\.\s*(\d{1,2})\s*d\.\s*(\d{1,2})\s*d\.'
    )
    all_matches = [(mm.start(), mm.groups()) for mm in day_pat.finditer(text)]
    if not all_matches:
        log_warning(f"{kind_label}: nerasta nė vienos 'Pakuotė N d. N d. N d.' eilutės - PDF formatas pasikeitė.")
        return None

    best = None
    for m in re.finditer(re.escape(STREET), text):
        # patikra, kad tai tikrai jūsų gyvenvietės blokas (o ne kita gyvenvietė)
        if VILLAGE not in text[max(0, m.start() - 1200): m.end() + 200]:
            continue
        street_pos = m.start()
        nearest = min(all_matches, key=lambda pm: abs(pm[0] - street_pos))
        best = nearest[1]
        break

    if best is None:
        log_warning(f"{kind_label}: nerastas jūsų adreso blokas su datomis - PDF formatas pasikeitė arba adresas kitoje grupėje.")
        return None
    return list(zip(months, (int(g) for g in best)))


# --------------------------------------------------------------------------
# 2) STIKLAS (PDF): gyvenvietės grupė "(išskyrus ...)" - VIENA diena per
#    ketvirtį; kuriam mėnesiui priklauso, nustatoma pagal skaičiaus x-poziciją.
# --------------------------------------------------------------------------

def _group_words_into_lines(words, tol=3.0):
    """Sugrupuoja pdfplumber žodžius į eilutes pagal 'top' koordinatę."""
    rows = defaultdict(list)
    for w in words:
        rows[round(w["top"] / tol)].append(w)
    lines = []
    for key in sorted(rows):
        ws = sorted(rows[key], key=lambda x: x["x0"])
        lines.append({
            "top": min(x["top"] for x in ws),
            "words": ws,
            "text": " ".join(x["text"] for x in ws),
        })
    return lines


def parse_stiklas_pdf(content, kind_label="Stiklas"):
    """Grąžina [(month_num, day)] (viena data) arba None."""
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        pages_words = [p.extract_words() for p in pdf.pages]

    # Mėnesių stulpelių x-centrai (antraštė kartojasi kiekviename puslapyje).
    month_centers = {}  # month_num -> x_center
    for words in pages_words:
        for w in words:
            key = w["text"].strip().lower()
            if key in MONTH_NAMES:
                month_centers[MONTH_NAMES[key]] = (w["x0"] + w["x1"]) / 2
    if not month_centers:
        log_warning(f"{kind_label}: nerasti mėnesių stulpeliai (antraštė) - PDF formatas pasikeitė.")
        return None

    for words in pages_words:
        for line in _group_words_into_lines(words):
            t = line["text"]
            # Mūsų grupė: gyvenvietė "(išskyrus kai kurias gatves)", kur jūsų
            # gatvė NEišvardinta kaip išimtis -> vadinasi ji priklauso šiai grupei.
            if VILLAGE in t and "išskyrus" in t and STREET not in t:
                # Dienų skaičiai toje pačioje lentelės eilutėje (skaičiaus tekstas
                # gali stovėti kelias pikseles aukščiau/žemiau už adreso tekstą).
                # Kiekvieną skaičių priskiriame artimiausiam mėnesio stulpeliui,
                # todėl veikia ir su viena, ir su keliomis stiklo datomis.
                cands = [
                    w for w in words
                    if abs(w["top"] - line["top"]) < 20 and re.fullmatch(r"\d{1,2}", w["text"])
                    # tik stulpelių zonoje (dešiniau už adreso tekstą)
                    and w["x0"] > min(month_centers.values()) - 60
                ]
                if not cands:
                    log_warning(f"{kind_label}: rasta jūsų grupė, bet nerasta dienos skaičiaus.")
                    return None

                pairs = []
                notes = []
                for w in cands:
                    cx = (w["x0"] + w["x1"]) / 2
                    month_num, center = min(month_centers.items(), key=lambda kv: abs(kv[1] - cx))
                    pair = (month_num, int(w["text"]))
                    if pair not in pairs:
                        pairs.append(pair)
                        notes.append(f"{w['text']}(x={cx:.0f}->mėn.{month_num})")
                log_note(
                    f"{kind_label}: datos pagal x-poziciją stulpeliuose: "
                    f"{', '.join(notes)}. Jei atrodo ne tas mėnuo - patikrinkite PDF vizualiai."
                )
                return pairs

    log_warning(f"{kind_label}: nerasta jūsų (išskyrus ...) grupė - PDF formatas pasikeitė arba adresas kitoje grupėje.")
    return None


# --------------------------------------------------------------------------
# 3) XLSX (visos rūšys): datos tekstu ("8d., 22d.,"), mėnesiai - stulpeliuose.
# --------------------------------------------------------------------------

def _month_header(value):
    """„Sausis" -> (1, None); „Gruodis '2026" -> (12, 2026); kita -> None."""
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"([^\W\d_]+)\W*(20\d{2})?\W*", value.strip().lower())
    if not m or m.group(1) not in MONTH_NAMES:
        return None
    return MONTH_NAMES[m.group(1)], int(m.group(2)) if m.group(2) else None


def parse_xlsx(content, kind_label):
    """Grąžina [(month_num, day, metai arba None), ...] arba None."""
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))

        # Antraštės eilutė = ta, kurioje >=3 langeliai yra mėnesių pavadinimai.
        for header_idx, row in enumerate(rows):
            month_cols = {i: h for i, h in enumerate(map(_month_header, row)) if h}
            if len(month_cols) >= 3:
                break
        else:
            continue

        # Neatpažintas stulpelis tarp mėnesių reikštų tyliai prarastą mėnesį.
        unknown = [row[i] for i in range(min(month_cols), len(row))
                   if row[i] is not None and i not in month_cols]
        if unknown:
            log_warning(f"{kind_label}: neatpažinti stulpeliai antraštėje: {unknown}.")
            return None

        # Gatvė gali turėti po eilutę kiekvienam namui - surenkame visų datas.
        variants = set()
        for row in rows[header_idx + 1:]:
            row_text = " ".join(str(v) for v in row if v is not None)
            if VILLAGE in row_text and STREET in row_text:
                variants.add(tuple(
                    (month, int(d), year)
                    for i, (month, year) in month_cols.items()
                    if row[i] is not None
                    for d in re.findall(r'(\d{1,2})\s*d', str(row[i]))
                ))

        if not variants:
            log_warning(f"{kind_label}: XLSX lape nerasta jūsų adreso eilutės.")
            return None
        if len(variants) > 1:
            # Neaišku, kurios datos mūsų - geriau klaida nei neteisingas grafikas.
            log_warning(f"{kind_label}: jūsų gatvės namams nurodytos skirtingos datos - reikia tikslinti pagal namo nr.")
            return None
        pairs = list(variants.pop())
        if not pairs:
            log_warning(f"{kind_label}: rasta jūsų eilutė, bet nepavyko ištraukti dienų.")
            return None
        return pairs

    log_warning(f"{kind_label}: XLSX faile nerasta antraštės su mėnesiais.")
    return None


# --------------------------------------------------------------------------
# Datos -> .ics
# --------------------------------------------------------------------------

def to_dates(month_day_pairs, year):
    """[(month_num, day[, metai]), ...] -> [datetime.date, ...].

    year - dokumento metai; naudojami, jei prie datos metai nenurodyti.
    """
    dates = []
    for month_num, day, *own_year in month_day_pairs:
        date_year = (own_year[0] if own_year else None) or year
        try:
            dates.append(datetime.date(date_year, month_num, int(day)))
        except ValueError as e:
            log_warning(f"Neteisinga data {date_year}-{month_num}-{day}: {e}")
    return dates


def make_ics(events):
    """
    events: list of (pickup_date, type_label)
      pickup_date - diena, kada realiai atvažiuoja šiukšliavežis.
      type_label  - pvz. "Buitinės atliekos".

    Kiekvienam įvykiui sukuriamas visos dienos įvykis DIENĄ PRIEŠ išvežimą
    (nes konteinerį reikia išnešti vakare), pavadinimu
    "Buitinės atliekos rytoj vasario 18", su priminimu (VALARM) tos pačios
    vakaro dienos 18:00 - jį telefone galima "snūzinti".

    DTSTAMP yra deterministinis (ne dabartinis laikas), kad tas pats grafikas
    generuotų BAITAIS IDENTIŠKĄ failą - tada GitHub Actions nedaro naujo
    commit'o, o telefonas neimportuoja iš naujo, kol grafikas realiai
    nepasikeitė.
    """
    cal = Calendar()
    cal.add("prodid", "-//atlieku grafikas//nemenkom.lt//")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", "Atliekų grafikas")

    for pickup_date, type_label in sorted(events, key=lambda e: (e[0], e[1])):
        remind_date = pickup_date - datetime.timedelta(days=1)
        month = MONTH_GENITIVE[pickup_date.month]
        summary = f"{type_label} rytoj {month} {pickup_date.day}"

        ev = Event()
        ev.add("summary", summary)
        # Visos dienos įvykis priminimo dieną (diena prieš išvežimą).
        ev.add("dtstart", remind_date)
        ev.add("dtend", remind_date + datetime.timedelta(days=1))
        # Deterministinis DTSTAMP (priminimo dienos vidurnaktis).
        ev.add("dtstamp", datetime.datetime.combine(remind_date, datetime.time(0, 0)))
        ev["uid"] = f"{pickup_date.isoformat()}-{type_label.replace(' ', '')}@atliekos"

        # Priminimas priminimo dienos 18:00 (REMINDER_HOUR val. po vidurnakčio).
        alarm = Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("description", summary)
        alarm.add("trigger", datetime.timedelta(hours=REMINDER_HOUR))
        ev.add_component(alarm)

        cal.add_component(ev)
    return cal.to_ical()


def handle_category(links, key, type_label, pdf_parser):
    """Apdoroja vieną atliekų rūšį; grąžina įvykių sąrašą, žymi problemas."""
    if key not in links:
        log_problem(type_label, "nuorodos į grafiką nerasta puslapyje.")
        return []
    url = requests.compat.urljoin(BASE_URL, links[key])
    content = download(url)
    # Formatą nustatome pagal turinį (XLSX yra ZIP, prasideda „PK").
    parser = parse_xlsx if content.startswith(b"PK") else pdf_parser
    result = parser(content, kind_label=type_label)
    if not result:
        # detalią priežastį jau įrašė parseris; pažymime kaip realią problemą
        log_problem(type_label, "nepavyko ištraukti nė vienos datos (formatas pasikeitė?).")
        return []
    # Metai - iš failo pavadinimo: kitų metų grafikas įkeliamas dar gruodį.
    year = _newness(links[key])[0] or datetime.date.today().year
    return [(d, type_label) for d in to_dates(result, year)]


def main():
    if not VILLAGE or not STREET:
        print(
            "KLAIDA: nenustatyti ADDR_VILLAGE ir/ar ADDR_STREET aplinkos kintamieji.\n"
            "GitHub Actions: pridėkite juos kaip Secrets (Settings -> Secrets -> Actions).\n"
            "Lokaliai: ADDR_VILLAGE=... ADDR_STREET=... python3 generate_calendar.py",
            file=sys.stderr,
        )
        sys.exit(2)

    links = find_current_links()
    all_events = []

    all_events += handle_category(links, "pakuotes", "Pakuočių atliekos", parse_pakuotes_pdf)
    all_events += handle_category(links, "stiklas", "Stiklo atliekos", parse_stiklas_pdf)
    all_events += handle_category(links, "buitines", "Buitinės atliekos", parse_pakuotes_pdf)

    if all_events:
        ics_bytes = make_ics(all_events)
        with open("atliekos.ics", "wb") as f:
            f.write(ics_bytes)
        print(f"OK: sugeneruota {len(all_events)} įvykių -> atliekos.ics")
    else:
        print("NIEKO nesugeneruota - žr. warnings.log", file=sys.stderr)

    # warnings.log perrašomas (ne pridedamas), kad be pakeitimų failas nesikeistų.
    with open("warnings.log", "w", encoding="utf-8") as f:
        if PROBLEMS:
            f.write(f"BŪSENA: PROBLEMA - nepavyko atnaujinti: {', '.join(sorted(set(PROBLEMS)))}\n\n")
        else:
            f.write("BŪSENA: OK - visi grafikai perskaityti sėkmingai.\n\n")
        if WARNINGS:
            f.write("Detalės:\n")
            for w in WARNINGS:
                f.write("  " + w + "\n")
        if NOTES:
            f.write("\nInformacija:\n")
            for n in NOTES:
                f.write("  " + n + "\n")

    # Jei buvo realių problemų - baigiame klaidos kodu, kad GitHub Actions
    # paraustų ir atsiųstų el. laišką. Failai jau įrašyti/commit'inami.
    if PROBLEMS:
        print(f"::error::Nepavyko atnaujinti: {', '.join(sorted(set(PROBLEMS)))}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
