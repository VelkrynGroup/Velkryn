"""Country table for help.getCountriesList (iso2, English name, dial code, number pattern)."""
from __future__ import annotations

import zlib

_RAW = """\
AF|Afghanistan|93|XX XXX XXXX
AL|Albania|355|XX XXX XXXX
DZ|Algeria|213|XXX XX XX XX
AR|Argentina|54|XX XXXX XXXX
AM|Armenia|374|XX XXX XXX
FT|Anonymous Numbers|888|XXXX XXXX
AU|Australia|61|X XXXX XXXX
AT|Austria|43|XXX XXXXXXX
AZ|Azerbaijan|994|XX XXX XX XX
BH|Bahrain|973|XXXX XXXX
BD|Bangladesh|880|XX XXXX XXXX
BY|Belarus|375|XX XXX XX XX
BE|Belgium|32|XXX XX XX XX
BO|Bolivia|591|X XXX XXXX
BA|Bosnia and Herzegovina|387|XX XXX XXX
BR|Brazil|55|XX XXXXX XXXX
BG|Bulgaria|359|XX XXX XXXX
KH|Cambodia|855|XX XXX XXX
CA|Canada|1|XXX XXX XXXX
CL|Chile|56|X XXXX XXXX
CN|China|86|XXX XXXX XXXX
CO|Colombia|57|XXX XXX XXXX
CR|Costa Rica|506|XXXX XXXX
HR|Croatia|385|XX XXX XXXX
CU|Cuba|53|X XXX XXXX
CY|Cyprus|357|XX XXXXXX
CZ|Czech Republic|420|XXX XXX XXX
DK|Denmark|45|XX XX XX XX
DO|Dominican Republic|1|XXX XXX XXXX
EC|Ecuador|593|XX XXX XXXX
EG|Egypt|20|XX XXXX XXXX
SV|El Salvador|503|XXXX XXXX
EE|Estonia|372|XXXX XXXX
ET|Ethiopia|251|XX XXX XXXX
FI|Finland|358|XX XXX XXXX
FR|France|33|X XX XX XX XX
GE|Georgia|995|XXX XX XX XX
DE|Germany|49|XXX XXXXXXXX
GH|Ghana|233|XX XXX XXXX
GR|Greece|30|XXX XXX XXXX
GT|Guatemala|502|XXXX XXXX
HN|Honduras|504|XXXX XXXX
HK|Hong Kong|852|XXXX XXXX
HU|Hungary|36|XX XXX XXXX
IS|Iceland|354|XXX XXXX
IN|India|91|XXXXX XXXXX
ID|Indonesia|62|XXX XXXX XXXX
IR|Iran|98|XXX XXX XXXX
IQ|Iraq|964|XXX XXX XXXX
IE|Ireland|353|XX XXX XXXX
IL|Israel|972|XX XXX XXXX
IT|Italy|39|XXX XXX XXXX
JM|Jamaica|1|XXX XXX XXXX
JP|Japan|81|XX XXXX XXXX
JO|Jordan|962|X XXXX XXXX
KZ|Kazakhstan|7|XXX XXX XX XX
KE|Kenya|254|XXX XXXXXX
KW|Kuwait|965|XXXX XXXX
KG|Kyrgyzstan|996|XXX XXX XXX
LA|Laos|856|XX XX XXX XXX
LV|Latvia|371|XX XXX XXX
LB|Lebanon|961|XX XXX XXX
LY|Libya|218|XX XXX XXXX
LT|Lithuania|370|XXX XXXXX
LU|Luxembourg|352|XXX XXX XXX
MO|Macau|853|XXXX XXXX
MY|Malaysia|60|XX XXXX XXXX
MV|Maldives|960|XXX XXXX
MT|Malta|356|XXXX XXXX
MX|Mexico|52|XX XXXX XXXX
MD|Moldova|373|XX XXX XXX
MN|Mongolia|976|XX XX XXXX
ME|Montenegro|382|XX XXX XXX
MA|Morocco|212|XX XXX XXXX
MM|Myanmar|95|X XXX XXXX
NP|Nepal|977|XX XXXX XXXX
NL|Netherlands|31|X XX XX XX XX
NZ|New Zealand|64|XX XXX XXXX
NI|Nicaragua|505|XXXX XXXX
NG|Nigeria|234|XXX XXX XXXX
MK|North Macedonia|389|XX XXX XXX
NO|Norway|47|XXX XX XXX
OM|Oman|968|XXXX XXXX
PK|Pakistan|92|XXX XXXXXXX
PA|Panama|507|XXXX XXXX
PY|Paraguay|595|XXX XXX XXX
PE|Peru|51|XXX XXX XXX
PH|Philippines|63|XXX XXX XXXX
PL|Poland|48|XXX XXX XXX
PT|Portugal|351|XXX XXX XXX
PR|Puerto Rico|1|XXX XXX XXXX
QA|Qatar|974|XXXX XXXX
RO|Romania|40|XXX XXX XXX
RU|Russian Federation|7|XXX XXX XX XX
SA|Saudi Arabia|966|XX XXX XXXX
RS|Serbia|381|XX XXX XXXX
SG|Singapore|65|XXXX XXXX
SK|Slovakia|421|XXX XXX XXX
SI|Slovenia|386|XX XXX XXX
ZA|South Africa|27|XX XXX XXXX
KR|South Korea|82|XX XXXX XXXX
ES|Spain|34|XXX XX XX XX
LK|Sri Lanka|94|XX XXX XXXX
SE|Sweden|46|XX XXX XX XX
CH|Switzerland|41|XX XXX XX XX
SY|Syria|963|XXX XXX XXX
TW|Taiwan|886|XXX XXX XXX
TJ|Tajikistan|992|XX XXX XXXX
TZ|Tanzania|255|XX XXX XXXX
TH|Thailand|66|XX XXX XXXX
TN|Tunisia|216|XX XXX XXX
TR|Turkey|90|XXX XXX XXXX
TM|Turkmenistan|993|XX XXXXXX
UA|Ukraine|380|XX XXX XXXX
AE|United Arab Emirates|971|XX XXX XXXX
GB|United Kingdom|44|XXXX XXXXXX
US|United States|1|XXX XXX XXXX
UY|Uruguay|598|X XXX XXXX
UZ|Uzbekistan|998|XX XXX XXXX
VE|Venezuela|58|XXX XXX XXXX
VN|Vietnam|84|XX XXXX XXXX
YE|Yemen|967|XXX XXX XXX
ZM|Zambia|260|XX XXX XXXX
ZW|Zimbabwe|263|XX XXX XXXX
"""

COUNTRIES = [tuple(line.split("|")) for line in _RAW.splitlines() if line.strip()]
HASH = zlib.crc32(_RAW.encode()) & 0x7FFFFFFF


def countries_tl(TL) -> list:
    return [TL.from_dict({
        "_": "help.country", "hidden": False, "iso2": iso.upper(), "default_name": name, "name": name,
        "country_codes": [TL.from_dict({"_": "help.countryCode", "country_code": code, "prefixes": [],
                                        "patterns": [pattern]})],
    }) for iso, name, code, pattern in COUNTRIES]
