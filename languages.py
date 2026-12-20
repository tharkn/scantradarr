"""Languages the app can translate into. Only French for now.

To add one, add an entry, then check that the two lettering fonts have all its letters and that
typography() in translate.py suits it.

prompt   how Claude is told about it
forms    informal and formal "you", kept consistent by the glossary
hyphens  pyphen dictionary
words    common words, without accents, to recognise files already in that language
"""

# Languages that can be chosen in Settings but are not supported yet: nothing is translated into them. To support one, move
# it to LANGUAGES with the fields above.
PLANNED = {"es": "Spanish", "pt": "Portuguese", "it": "Italian", "de": "German", "nl": "Dutch", "pl": "Polish",
           "ru": "Russian", "tr": "Turkish", "id": "Indonesian", "vi": "Vietnamese", "ar": "Arabic"}

ENGLISH = set("the you is are was were to of and that what it this my your have has with not for be we he "
              "she they his her from but will can do just all if there".split())

LANGUAGES = {
    "fr": {
        "name": "French", "prompt": "French (France)", "forms": ("tu", "vous"), "hyphens": "fr",
        "words": set("je tu il elle nous vous ils est sont suis pas les des une du de la le dans mais que qui avec "
                     "ce cette ca sur ne et ou mon ton moi toi tout bien plus c j qu n".split()),
    },
}
