import re
import unicodedata
from difflib import SequenceMatcher

from .storage import read_json


def key(name):
    plain = unicodedata.normalize("NFKD", re.sub(r"\([^()]*\)", "", name))
    return " ".join("".join(char for char in plain.casefold() if not unicodedata.combining(char)).split())


class Names:
    def __init__(self, config):
        aliases = config / "apelidos.json"
        ignored = config / "ignorar.txt"
        aliases = read_json(aliases) if aliases.is_file() else {}
        self.aliases = {name.casefold(): canonical for name, canonical in aliases.items()}
        self.canonicals = {key(canonical): canonical for canonical in aliases.values()}
        spellings = self.aliases.keys() | {name.casefold() for name in aliases.values()}
        alternatives = "|".join(re.escape(name) for name in sorted(spellings, key=lambda name: (-len(name), name)))
        self.pattern = re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE) if alternatives else None
        lines = ignored.read_text(encoding="utf-8-sig").splitlines() if ignored.is_file() else []
        self.ignored = {self.identity(line) for line in lines if line.strip() and not line.lstrip().startswith("#")}

    def normalize(self, text):
        if self.pattern is None:
            return text
        return self.pattern.sub(lambda match: self.aliases.get(match[0].casefold(), match[0]), text)

    def identity(self, name):
        return key(self.normalize(name))

    def canonical(self, name):
        normal = self.normalize(name)
        return self.canonicals.get(key(normal), normal)

    def compatible(self, name, repository_slug):
        def compact(value):
            return re.sub(r"[\W_]+", "", self.identity(value))

        return bool(compact(name)) and compact(name) == compact(repository_slug.removesuffix(".git"))

    def same_citation(self, first, second):
        left, right = (self.identity(name).removesuffix(" skills").removesuffix(" skill") for name in (first, second))
        return left == right or self.compatible(left, right) or (
            min(len(left), len(right)) >= 6
            and re.findall(r"\d+", left) == re.findall(r"\d+", right)
            and SequenceMatcher(None, left, right).ratio() >= 0.84
        )
