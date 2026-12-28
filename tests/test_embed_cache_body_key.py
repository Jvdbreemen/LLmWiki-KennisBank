"""De embedding-cache sleutelt op de body, niet op de bytes van het bestand.

doc_text() strips de frontmatter, dus alleen de body wordt ooit geembed. Toch
invalideerde de cache op file_hash(). Een statuswissel `unverified` -> `current`
herschreef de frontmatter, veranderde de file-hash en dwong een herberekening af
die een bit-identieke vector opleverde. Gemeten op een echte vault: 578
promoties over twee dagen, dus 578 overbodige embeddings, elk bovendien goed
voor een volledige herschrijving van een cachebestand van 300 MB.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _embeddings as emb  # noqa: E402

BODY = "De router draait RouterOS 7.24 en de bootloader is bijgewerkt."


class EmbedCacheBodyKeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-embcache-"))
        self.f = self.tmp / "m.md"
        self._write("unverified")
        self.calls = 0
        self._echt_embed = emb.embed
        self._echt_id = emb.embed_id
        emb.embed = self._nep_embed
        emb.embed_id = lambda: "testmodel:1"

    def tearDown(self):
        import shutil
        emb.embed = self._echt_embed
        emb.embed_id = self._echt_id
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _nep_embed(self, *a, **k):
        self.calls += 1
        return [0.1, 0.2, 0.3]

    def _write(self, status: str, body: str = BODY):
        self.f.write_text(
            f"---\ntype: memory\nstatus: {status}\ncreated: 2026-08-23\n---\n\n{body}\n",
            encoding="utf-8")

    def test_statuswissel_is_een_cache_hit(self):
        """De regressie: alleen de frontmatter wijzigt, de vector kan niet bewegen."""
        cache: dict = {}
        self.assertIsNotNone(emb.get_cached(self.f, cache))
        self.assertEqual(self.calls, 1, "eerste keer embedt hij")

        voor = emb.file_hash(self.f)
        self._write("current")
        self.assertNotEqual(emb.file_hash(self.f), voor,
                            "opzet: de file-hash verandert wel degelijk")

        self.assertIsNotNone(emb.get_cached(self.f, cache))
        self.assertEqual(self.calls, 1,
                         "een statuswissel mag geen herberekening kosten")

    def test_body_wijziging_is_een_cache_miss(self):
        cache: dict = {}
        emb.get_cached(self.f, cache)
        self.assertEqual(self.calls, 1)
        self._write("unverified", body="Een heel andere bewering.")
        emb.get_cached(self.f, cache)
        self.assertEqual(self.calls, 2, "een andere body moet wel opnieuw")

    def test_entry_zonder_text_hash_is_een_miss(self):
        """Het md5-migratiepad is weg: een entry zonder sha256-body-hash telt niet."""
        cache = {str(self.f): {"hash": emb.file_hash(self.f),
                               "id": "testmodel:1",
                               "dim": 3, "embedding": [0.1, 0.2, 0.3]}}
        self.assertIsNotNone(emb.get_cached(self.f, cache))
        self.assertEqual(self.calls, 1, "niet-adopteerbare entry wordt opnieuw geembed")
        self.assertIn("text_hash", cache[str(self.f)],
                      "de nieuwe entry krijgt een sha256-body-hash")

    def test_ander_model_blijft_altijd_een_miss(self):
        cache: dict = {}
        emb.get_cached(self.f, cache)
        self.assertEqual(self.calls, 1)
        emb.embed_id = lambda: "anandermodel:1"
        emb.get_cached(self.f, cache)
        self.assertEqual(self.calls, 2,
                         "vectoren van twee modellen worden nooit gemengd")


if __name__ == "__main__":
    unittest.main()


class Sha256CacheKeyTest(unittest.TestCase):
    """sha256[:16] als identiteit, zonder het corpus opnieuw te embedden.

    De overstap van md5[:8] invalideert per definitie elke opgeslagen sleutel.
    Naief kost dat een volledige her-embedding: gemeten ~3,1 s per document over
    3981 entries, ruim drie uur lokale GPU-tijd voor vectoren die bit-identiek
    zijn aan wat er al ligt. Deze tests bewaken het pad dat dat vermijdt.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-sha-"))
        self.f = self.tmp / "m.md"
        self.f.write_text(
            "---\ntype: memory\nstatus: unverified\n---\n\n" + BODY + "\n",
            encoding="utf-8")
        self.calls = 0
        self._echt_embed, self._echt_id = emb.embed, emb.embed_id
        emb.embed = self._nep_embed
        emb.embed_id = lambda: "testmodel:1"

    def tearDown(self):
        import shutil
        emb.embed, emb.embed_id = self._echt_embed, self._echt_id
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _nep_embed(self, *a, **k):
        self.calls += 1
        return [0.1, 0.2, 0.3]

    def test_identiteit_is_sha256_op_16_hex(self):
        import hashlib
        data = b"wat dan ook"
        self.assertEqual(emb.bytes_hash(data),
                         hashlib.sha256(data).hexdigest()[:16])
        self.assertEqual(len(emb.bytes_hash(data)), 16)
        self.assertNotEqual(emb.bytes_hash(data),
                            hashlib.md5(data).hexdigest()[:8])

    def test_sha256_text_hash_entry_is_een_hit(self):
        body = emb.doc_text(self.f)
        entry = {"hash": emb.file_hash(self.f),
                 "text_hash": emb.bytes_hash(body.encode("utf-8")),
                 "id": "testmodel:1", "dim": 3, "embedding": [0.1, 0.2, 0.3]}
        cache = {str(self.f): entry}
        vec = emb.get_cached(self.f, cache)
        self.assertIsNotNone(vec)
        self.assertEqual(self.calls, 0, "sha256-body-hash matcht en blijft geldig")
        self.assertIs(cache[str(self.f)], entry, "geen stille herschrijving")

    def test_md5_acht_teken_entry_wordt_niet_geadopteerd(self):
        """Het oude md5-tijdperk kent geen geldige body-identiteit meer."""
        body = emb.doc_text(self.f)
        import hashlib
        md5_body = hashlib.md5(body.encode("utf-8")).hexdigest()[:8]
        cache = {str(self.f): {
            "hash": "12345678",
            "text_hash": md5_body,
            "id": "testmodel:1", "dim": 3, "embedding": [0.1, 0.2, 0.3]}}
        emb.get_cached(self.f, cache)
        self.assertEqual(self.calls, 1, "8-teken md5-sleutel matcht niet -> opnieuw")
        self.assertEqual(len(cache[str(self.f)]["text_hash"]), 16)

    def test_gewijzigde_body_herberekent(self):
        """Een sha256-entry van een andere body mag niet worden geadopteerd."""
        cache = {str(self.f): {
            "hash": "12345678",
            "text_hash": emb.bytes_hash(b"een heel andere tekst"),
            "id": "testmodel:1", "dim": 3, "embedding": [0.1, 0.2, 0.3]}}
        emb.get_cached(self.f, cache)
        self.assertEqual(self.calls, 1, "oude sleutel matcht niet -> opnieuw")

    def test_body_key_is_sha256_en_niet_persistent(self):
        import hashlib
        import _sweeputil as su
        self.assertEqual(su.body_key(" tekst "),
                         hashlib.sha256(b"tekst").hexdigest())
