"""Turkish first-name gender resolver for natural '{{hitap}}' salutations (Bey / Hanım / Unisex safe fallback)."""

from __future__ import annotations

import re

TR_ASCII_MAP = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")


def _norm(name: str) -> str:
    s = (name or "").strip().translate(TR_ASCII_MAP).lower()
    return re.sub(r"[^a-z]", "", s)


def _norm_variants(name: str) -> list[str]:
    base = _norm(name)
    if not base:
        return []
    # Also handle Apollo's transliterated umlauts: oe->o, ue->u (e.g. goekhan->gokhan, sueleyman->suleyman)
    de_umlaut = base.replace("oe", "o").replace("ue", "u")
    return [base] if de_umlaut == base else [base, de_umlaut]


# Clearly unisex / ambiguous Turkish names -> NEVER append Bey or Hanım (just use first name!)
UNISEX_NAMES = {
    "deniz", "umut", "ozgur", "evren", "bilge", "ilke", "doga", "gunes", "toprak",
    "yagmur", "yagiz", "aydin", "can", "cemre", "cicek", "dicle", "ege", "ekin",
    "eren", "gokce", "gokhan", "ilhan", "ilkay", "ipek", "isik", "kaya", "kuzey",
    "meric", "nefes", "nur", "okay", "olcay", "onur", "ozge", "ozlem", "pamir",
    "ruy", "safa", "sefa", "selin", "seray", "sevgi", "sonay", "tuncay", "ulku",
    "yildiz", "yucel", "yuksel", "zeynep", "bilal", "devrim", "doruk", "guney",
    "hazar", "miray", "oyku", "ruzgar", "sarp", "sezer", "taner", "tunay", "yaman",
    "yetkili", "yonetim", "info", "bilgi", "satinalma", "admin",
}

# Remove clearly gendered names accidentally in unisex set above
UNISEX_SAFE = {
    "deniz", "umut", "evren", "bilge", "ilke", "doga", "gunes", "toprak",
    "cemre", "dicle", "ege", "ekin", "ilkay", "isik", "meric", "nefes", "olcay",
    "sonay", "ulku", "yuksel", "devrim", "guney", "sezer", "tunay",
    "gokce", "berke", "beren", "armagan", "aslihan", "cagla",
    "mutlu", "saygin", "seckin", "tekin", "tutku",
    "yagmur", "yetkili", "yonetim", "info", "bilgi",
}

MALE_NAMES = {
    "abdullah", "abdurrahman", "adem", "adnan", "ahmet", "akif", "akin", "alaattin",
    "ali", "alican", "alihan", "alparslan", "alper", "alperen", "altan", "altug",
    "anil", "arif", "arslan", "aslan", "ata", "atakan", "atilla", "atila", "aydin",
    "ayhan", "aykut", "aytac", "aytekin", "aziz", "bahadir", "bahri", "baris",
    "batuhan", "bayram", "bedirhan", "behcet", "bekir", "berat", "berk", "berkan",
    "berkay", "bilal", "birol", "bora", "bugra", "bulent", "bunyamin", "burak",
    "burhan", "cafer", "cagatay", "cagdas", "caglar", "cagri", "can", "canberk",
    "caner", "celal", "celil", "cem", "cemal", "cemil", "cengiz", "cengizhan",
    "cenk", "cevdet", "cihan", "cihangir", "cihat", "coskun", "cumhur", "davut",
    "demir", "dervis", "dogan", "dogukan", "doruk", "dursun", "ebubekir", "efe",
    "efekan", "egemen", "ekrem", "emin", "emir", "emirhan", "emrah", "emre",
    "emrullah", "ender", "enes", "engin", "enis", "enver", "eray", "ercan",
    "ercument", "erdal", "erdem", "erdinc", "erdogan", "eren", "ergin", "ergun",
    "erhan", "erkan", "erman", "erol", "ersan", "ersin", "ertan", "ertugrul",
    "esat", "ethem", "eyup", "eyyup", "fahrettin", "fahri", "faik", "faruk",
    "fatih", "fehmi", "ferdi", "ferhat", "feridun", "ferit", "fethi", "fevzi",
    "feyyaz", "feyzi", "firat", "fuat", "furkan", "galip", "gazi", "gokhan",
    "gokmen", "goksel", "goktug", "gorkem", "guray", "gurcan", "gurhan", "gurkan",
    "gursel", "guven", "haci", "hakan", "hakki", "haldun", "halil", "halim",
    "halis", "halit", "haluk", "hamdi", "hamit", "hamza", "hanefi", "harun",
    "hasan", "hasim", "hayati", "haydar", "hayrettin", "hayri", "hazar", "hikmet",
    "hilmi", "huseyin", "husnu", "ibrahim", "idris", "ihsan", "ilker", "ilhan",
    "ilyas", "imran", "irfan", "isa", "ishak", "iskender", "islam", "ismail",
    "ismet", "izzet", "kaan", "kadir", "kadri", "kahraman", "kamil", "kasim",
    "kaya", "kazim", "kemal", "kemalettin", "kenan", "kerem", "kerim", "kivanc",
    "koray", "korhan", "korkmaz", "korkut", "kubat", "kubilay", "kudret", "kursad",
    "kursat", "kutay", "kutlu", "kuzey", "levent", "lokman", "lutfi", "lutfu",
    "mahir", "mahmut", "mansur", "mazhar", "mehmet", "melih", "memduh", "menderes",
    "mert", "mertcan", "mesut", "mete", "metehan", "metin", "mevlut", "mikail",
    "miktat", "mirac", "mithat", "muammer", "muhammed", "muhammet", "muharrem",
    "muhittin", "muhsin", "muhtar", "murat", "mursel", "musa", "mustafa", "muzaffer",
    "naci", "nadir", "nafiz", "nail", "naim", "namik", "nasuh", "nazif", "nazim",
    "nazmi", "nebi", "necati", "necdet", "necip", "necmettin", "necmi", "nedim",
    "neil", "nevzat", "neyzen", "nihat", "niyazi", "nizam", "nizamettin", "nuh",
    "nurettin", "nuri", "nusret", "ogulcan", "ogun", "oguz", "oguzhan", "okan",
    "okay", "oktay", "omer", "onur", "orhan", "orkun", "osman", "ozan", "ozcan",
    "ozdemir", "ozer", "ozkan", "polat", "poyraz", "rafet", "ragip", "rahim",
    "rahmi", "ramazan", "rasim", "rasit", "rauf", "recai", "recep", "refik",
    "reha", "remzi", "resat", "resit", "resul", "ridvan", "rifat", "rifki",
    "riza", "rustem", "rustu", "sabahattin", "saban", "sabri", "sadettin", "sadik",
    "sadi", "sadri", "sadullah", "safa", "saffet", "sait", "sakir", "salih",
    "salim", "samet", "sami", "samir", "sancar", "sarp", "savas", "saygin",
    "sebahattin", "seckin", "sedat", "sefa", "sefer", "seha", "selahattin",
    "selami", "selcuk", "selim", "selman", "semih", "sener", "senol", "sercan",
    "serdal", "serdar", "sergen", "serhat", "serkan", "sermet", "sertac", "sertan",
    "server", "servet", "sevk", "sevket", "sevki", "seyfettin", "seyfi", "seyfullah",
    "seyhan", "seyit", "sezai", "sezgin", "sidki", "sinan", "sirri", "soner",
    "suat", "suayip", "suha", "sukru", "suleyman", "taha", "tahir", "tahsin",
    "talat", "talha", "talip", "tamer", "taner", "tanju", "tarik", "tarkan",
    "tayfun", "taylan", "tayyar", "tayyip", "tekin", "temel", "tevfik", "timur",
    "tolga", "tolgahan", "tufan", "tugay", "tugrul", "tuna", "tunahan", "tunc",
    "tuncer", "turan", "turgay", "turgut", "turhan", "turker", "turkmen", "ufuk",
    "ugur", "ugurcan", "ulas", "ulvi", "umit", "unal", "unsal", "utku", "uygar",
    "vahap", "vahdet", "vahid", "vahit", "vecbi", "vecdi", "vedat", "vefa",
    "vehbi", "veli", "veysel", "veysi", "volkan", "yagiz", "yahya", "yakup",
    "yalcin", "yaman", "yaser", "yasin", "yasar", "yavuz", "yekta", "yener",
    "yigit", "yildiray", "yildirim", "yilmaz", "yunus", "yusuf", "zafer",
    "zekai", "zekeriya", "zeki", "zihni", "ziya", "zuhal", "zuhtu", "zulfikar",
    "cemalettin", "ilhami", "yalim", "ozgur", "ozan", "arda", "aykut", "sencer",
    "yucel", "tuncay", "fettah", "sadun", "erdi", "mutlucan", "asim", "attila",
    "boray", "baver", "sinasi", "durmus", "gokberk", "mohamed", "onder",
    "hasancan", "diyaettin", "bartu", "dilaver", "vural", "abbas", "korcan",
    "hulusi", "oray", "ersoy", "tugcan", "birant", "baytun", "cahit", "zeynel",
    "ecmel", "kevork", "zaur", "valentin", "kevin", "tekin",
}

FEMALE_NAMES = {
    "acelya", "ada", "adile", "afet", "afife", "ahu", "ajda", "aleyna", "alime",
    "almila", "arzu", "asena", "asli", "aslihan", "asu", "asude", "asuman", "asya",
    "aybike", "aybuke", "ayca", "aycan", "aydan", "ayfer", "aygul", "ayhanim",
    "ayla", "aylin", "aynur", "ayperi", "aysel", "aysen", "aysenur", "ayse",
    "aysegul", "aysu", "aysun", "ayten", "azize", "azra", "bade", "bahar",
    "banu", "basak", "bedia", "bedriye", "begum", "behiye", "belgin", "belkis",
    "belma", "bengisu", "bengu", "bensu", "berfin", "beril", "berna", "berrak",
    "beste", "betul", "beyza", "bihter", "birgul", "birsen", "buket", "burcak",
    "burcin", "burcu", "buse", "busra", "cagla", "canan", "candan", "cansel",
    "cansu", "celile", "cemile", "ceren", "ceyda", "ceylan", "cicek", "cigdem",
    "damla", "defne", "demet", "derya", "dicle", "didem", "dilara", "dilay",
    "dilber", "dilek", "dilruba", "dondu", "duygu", "ebru", "ece", "ecem",
    "ecrin", "eda", "efsun", "ela", "elcin", "elif", "elmas", "elvan", "emel",
    "emine", "emriye", "eslem", "esma", "esmanur", "esra", "ethel", "evrim",
    "eylem", "eylul", "ezgi", "fadime", "fahriye", "fatma", "fatmanur", "fatos",
    "fazilet", "fehime", "ferah", "feray", "ferda", "feride", "feriha", "fethiye",
    "fevziye", "feyza", "fidan", "figen", "fikriye", "filiz", "firdevs", "fulya",
    "funda", "fusum", "fusun", "gamze", "gaye", "gizem", "gonca", "gonul",
    "gozde", "gul", "gulay", "gulbahar", "gulben", "gulcan", "gulcin", "guldan",
    "guldane", "gulden", "gulen", "guler", "gulfem", "gulhan", "gulistan",
    "gulizar", "gullu", "gulnaz", "gulnur", "gulperi", "gulruh", "gulsah",
    "gulsen", "gulseren", "gulsum", "gulten", "gunay", "guner", "gunnur", "guzin",
    "habibe", "hacer", "hadise", "hafize", "hale", "halide", "halime", "hamide",
    "hamiye", "handan", "hande", "hanife", "hanim", "hasibe", "hasret", "hatice",
    "hatun", "hava", "havva", "hayal", "hayriye", "hazal", "hazan", "helin",
    "hidayet", "hilal", "hira", "hulya", "humeyra", "huriye", "husna", "husniye",
    "iclal", "idil", "ikbal", "ikra", "ilayda", "ilgin", "ilknur", "imge", "inci",
    "ipek", "irem", "irmak", "isil", "isilay", "isin", "itir", "jale", "julide",
    "kader", "kadriye", "kamile", "kamuran", "kardelen", "kevsar", "kevser",
    "kezziban", "kibriye", "kubra", "kumsal", "lale", "lamia", "latife", "leman",
    "lerzan", "leyla", "lutfiye", "macide", "makbule", "malike", "mediha",
    "medine", "mehtap", "melahat", "melda", "melek", "meliha", "melike", "melis",
    "melisa", "melissa", "meltem", "menekse", "meral", "merih", "merve", "meryem",
    "mesude", "mevlude", "mihriban", "mina", "mine", "miray", "mualla", "muazzez",
    "muberra", "mucella", "mufide", "muge", "muhibbe", "mukadder", "mukaddes",
    "mukerrem", "munire", "munise", "muruvvet", "musaade", "muserref", "muveddet",
    "muyesser", "muzeyyen", "naciye", "nadide", "nadire", "nafiye", "nagehan",
    "nahide", "naile", "naime", "nalan", "naz", "nazan", "nazife", "nazli",
    "nazlican", "nazmiye", "nebahat", "nebile", "necla", "necmiye", "nedime",
    "nefise", "nehir", "neriman", "nermin", "nesibe", "neslihan", "nesrin",
    "neval", "nevin", "nevra", "nevriye", "nida", "nigar", "nihal", "nihan",
    "nil", "nilay", "nilgun", "nilufer", "nimet", "nisa", "nisan", "nisanur",
    "nuran", "nuray", "nurcan", "nurdan", "nurgul", "nurhan", "nuriye", "nursel",
    "nursen", "nurten", "oya", "oyku", "ozden", "ozge", "ozgul", "ozlem", "oznur",
    "pakize", "pelin", "pelinsu", "pembe", "perihan", "pervin", "petek", "pinar",
    "piraye", "rabia", "rahime", "rahmiye", "rana", "raziye", "refika", "remsiye",
    "remziye", "renk", "resmiye", "revan", "reyhan", "reym", "rezzan", "rukiye",
    "ruksan", "rumeysa", "ruya", "saadet", "sabiha", "sabriye", "sacide", "sadet",
    "sadiye", "safiye", "sahika", "sahinaz", "sahra", "saime", "sakine", "saliha",
    "salime", "samime", "sanem", "saniye", "sara", "sebahat", "sebile", "sebnem",
    "secil", "seda", "sedef", "seden", "sefa", "seher", "selcan", "selda", "selen",
    "selin", "selma", "selva", "selvi", "selvinaz", "sema", "semiha", "semra",
    "sena", "senay", "senem", "seniha", "serap", "seray", "seren", "serenay",
    "serife", "sermin", "serpil", "serra", "sertap", "sevcan", "sevda", "sevgi",
    "sevil", "sevilay", "sevim", "sevinc", "sevval", "seyhan", "seyma", "seza",
    "sezen", "sezgi", "sibel", "sidika", "sila", "simay", "simge", "sinem",
    "sirin", "solmaz", "songul", "su", "sude", "sudenaz", "sudenur", "sueda",
    "suheyla", "sukran", "sukriye", "sule", "sultan", "sumeyra", "sumeyye",
    "suna", "sunay", "suzan", "tuba", "tugba", "tugce", "tulay", "tulin",
    "turkan", "ulker", "ulviye", "ummu", "ummugulsum", "ummuhan", "umran",
    "vahide", "vasfiye", "vecibe", "vedia", "vesile", "vildan", "yagmur",
    "yaprak", "yaren", "yasemin", "yelda", "yeliz", "yesim", "yeter", "yildiz",
    "yonca", "yuksel", "yurdagul", "yurdanur", "zahide", "zakia", "zehra",
    "zekiye", "zeliha", "zennur", "zeren", "zerrin", "zeynep", "zinnur", "ziynet",
    "zubeyde", "zuhal", "zuleyha", "zulal", "zumra", "zumrut",
    "seyda", "rabiya", "cisel", "yasmin", "edanur",
}

# Remove any overlap with UNISEX_SAFE so unisex names ALWAYS stay neutral
MALE_NAMES -= UNISEX_SAFE
FEMALE_NAMES -= UNISEX_SAFE
# Remove zuhal from MALE_NAMES (female)
MALE_NAMES.discard("zuhal")


NON_PERSON_TOKENS = {
    "yetkili", "yonetim", "genel", "kurumsal", "iletisim", "satinalma", "satin",
    "bilgi", "info", "admin", "ofis", "office", "muhasebe", "destek", "servis",
    "merkez", "mudur", "mudurluk", "ekibi", "ekip", "vinc", "insaat", "muhendislik",
    "tasarim", "atolye", "atolyesi", "mimari", "maket", "garage", "nakliyat",
    "otomotiv", "kurtarici", "hizmet", "hizmetleri", "sanayi", "ticaret", "ltd",
    "sti", "as", "limited", "anonim", "sirketi", "elektrik", "mekanik", "makine",
    "makina", "demir", "celik", "metal", "enerji", "grup", "group", "yapi",
    "tesisat", "otomasyon", "kiralama", "platform", "hafriyat", "peyzaj",
    "beton", "prefabrik", "lojistik", "kompresor", "jenerator", "forklift",
    "teknik", "sistem", "sistemleri", "proje", "tarim", "gida", "tekstil",
    "export", "import", "ihracat", "ithalat", "takip", "sigorta", "pazarlama",
    "satis", "finans", "ik", "hr", "kalite", "uretim", "lojistik", "depo",
    "ins", "muh", "taah", "customer", "sales", "marketing", "support", "service",
    "contact", "hello", "hi", "team", "staff", "press", "media", "basin",
    "siparis", "order", "orders", "mail", "web", "site", "company", "corp",
    "holding", "karabuk", "istanbul", "ankara", "izmir", "bursa", "kocaeli",
    "safranbolu", "fabrika", "magaza", "magazasi", "sube", "merkezi",
}


def short_company_name(company_name: str | None) -> str:
    """Clean legal suffixes and trailing noise for natural '<Brand> Ekibi' greeting."""
    s = (company_name or "").strip()
    if not s:
        return "Değerli"
    if "|" in s:
        s = s.split("|", 1)[0]
    # Strip legal suffixes & common boilerplate
    s = re.sub(
        r"\b(san\.?\s*ve\s*tic\.?|ve\s+ticaret|san\.?|tic\.?|ltd\.?\s*şti\.?|ltd\.?|şti\.?|a\.ş\.?|aş|inş\.?|anonim\s+şirketi|limited\s+şirketi)\b",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"[\s.]+", " ", s).strip(" -–—,&.")
    words = s.split()
    if len(words) > 4:
        s = " ".join(words[:4])
    return s.strip(" -–—,&.") or "Değerli"


def is_non_person_name(full_name: str | None, company_name: str | None = None) -> bool:
    raw = (full_name or "").strip()
    if not raw or raw.startswith("("):
        return True
    # Normalize tokens
    tokens = [_norm(t) for t in re.split(r"[\s/|,.\-]+", raw) if _norm(t)]
    if not tokens:
        return True
    # If first token is a known human first name (including oe/ue variants), it's a real person
    # even if their surname happens to be 'Demir', 'Çelik', 'Tekin', etc.
    first_variants = _norm_variants(tokens[0])
    if any(v in (MALE_NAMES | FEMALE_NAMES | UNISEX_SAFE) for v in first_variants):
        return False
    if any(t in NON_PERSON_TOKENS for t in tokens):
        return True
    # Single-word names that are NOT known human first names -> treat as non-person ('<Company> Ekibi')
    if len(tokens) == 1:
        return True
    # If full_name matches company_name closely
    if company_name:
        comp_tokens = [_norm(t) for t in re.split(r"[\s/|,.\-]+", company_name) if len(_norm(t)) >= 3]
        if len(tokens) >= 1 and sum(1 for t in tokens if t in comp_tokens) >= len(tokens):
            return True
    return False


def resolve_hitap(full_name: str | None, company_name: str | None = None) -> str:
    """
    Returns natural Turkish salutation for '{{hitap}}':
      - 'Mehmet Ali Öztürk'         -> 'Mehmet Bey'
      - 'Çiğdem Baycan'             -> 'Çiğdem Hanım'
      - 'Deniz Güven'               -> 'Deniz' (unisex safe)
      - '(Yönetim / Yetkili Kişi)'  -> '<Şirket Adı> Ekibi'
      - 'Kale Vinç'                 -> 'Kale Vinç Ekibi'
    """
    if is_non_person_name(full_name, company_name):
        return f"{short_company_name(company_name)} Ekibi"

    raw = (full_name or "").strip().strip("()")
    tokens = [t for t in re.split(r"\s+", raw) if t]
    if not tokens:
        return f"{short_company_name(company_name)} Ekibi"

    first = tokens[0]
    first_display = first[0].upper() + first[1:] if len(first) > 1 else first.upper()
    vars1 = _norm_variants(first)

    if any(v in UNISEX_SAFE for v in vars1):
        return first_display
    if any(v in FEMALE_NAMES for v in vars1):
        return f"{first_display} Hanım"
    if any(v in MALE_NAMES for v in vars1):
        return f"{first_display} Bey"

    # Check second name if compound Turkish name (e.g. "M. Ali" or "H. İbrahim")
    if len(tokens) >= 2:
        vars2 = _norm_variants(tokens[1])
        sec_display = tokens[1][0].upper() + tokens[1][1:] if len(tokens[1]) > 1 else tokens[1].upper()
        if any(v in FEMALE_NAMES for v in vars2):
            return f"{sec_display} Hanım"
        if any(v in MALE_NAMES for v in vars2):
            return f"{sec_display} Bey"

    # Unknown / foreign / rare name -> safe neutral first name (never wrong gender!)
    return first_display
