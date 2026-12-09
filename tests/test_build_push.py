import json
import shutil
from pathlib import Path

import pytest

from cartometa.build.assets import write_hashed
from cartometa.build.push import CACHE_CONTROL, public_check, push_images

BASE = "https://img.example/"
REMOTE = "r2:bucket"


@pytest.fixture
def build(tmp_path):
    """What `cartometa-build --image-base https://img.example/` leaves behind: a
    `dist/` referencing two images per meta, and those images in `dist-img/`."""
    dist, images = tmp_path / "dist", tmp_path / "dist-img"
    metas = {}
    for identifiant in ("pl1", "pl2"):
        metas[identifiant] = {
            cle: "PL/" + write_hashed(
                images / "PL", f"{identifiant}.{cle[0]}", ".webp",
                f"{identifiant}-{cle}".encode(),
            )
            for cle in ("thumb", "full")
        }
    (dist / "data" / "h" / "c").mkdir(parents=True)
    (dist / "data" / "h" / "c" / "PL.json").write_text(json.dumps({"metas": metas}), "utf-8")
    (dist / "data" / "manifest.json").write_text(json.dumps({
        "image_base": BASE, "countries": {"PL": {"file": "h/c/PL.json", "count": 2}},
    }), "utf-8")
    return tmp_path


class FakeRclone:
    """rclone, reduced to the two calls the command makes, with a directory
    standing in for the bucket."""

    def __init__(self, bucket: Path, lose: int = 0, copy_code: int = 0):
        self.bucket = bucket
        self.lose = lose            # files the copy silently fails to deliver
        self.copy_code = copy_code
        self.calls: list[list[str]] = []

    def __call__(self, arguments, capture):
        self.calls.append(arguments)
        if arguments[0] == "lsf":
            assert arguments[-1] == REMOTE
            if not self.bucket.exists():
                return 3, ""
            noms = [p.relative_to(self.bucket).as_posix()
                    for p in self.bucket.rglob("*") if p.is_file()]
            return 0, "\n".join(noms) + "\n"
        assert arguments[0] == "copy" and arguments[2] == REMOTE
        source = Path(arguments[1])
        liste = Path(arguments[arguments.index("--files-from") + 1])
        noms = liste.read_text("utf-8").split()
        for nom in noms[: len(noms) - self.lose]:
            (self.bucket / nom).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source / nom, self.bucket / nom)
        return self.copy_code, ""

    @property
    def copies(self):
        return [c for c in self.calls if c[0] == "copy"]


def _ok(url):
    return 200, {"cache-control": CACHE_CONTROL}


def test_the_first_push_sends_every_referenced_image(build):
    rclone = FakeRclone(build / "bucket")

    resultat = push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    assert resultat["referenced"] == 4 and resultat["pushed"] == 4
    assert len(list((build / "bucket" / "PL").iterdir())) == 4
    assert resultat["warnings"] == []


def test_the_images_are_stored_with_the_immutable_cache_header(build):
    """`_headers` no longer covers the images once they leave Pages: the header has
    to travel with each object, or every view becomes a billed read of the bucket."""
    rclone = FakeRclone(build / "bucket")

    push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    copie = rclone.copies[0]
    assert copie[copie.index("--header-upload") + 1] == f"Cache-Control: {CACHE_CONTROL}"


def test_a_second_push_sends_nothing(build):
    rclone = FakeRclone(build / "bucket")
    push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    resultat = push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    assert resultat["pushed"] == 0
    assert len(rclone.copies) == 1


def test_only_what_the_bucket_lacks_is_sent(build):
    rclone = FakeRclone(build / "bucket")
    push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)
    perdue = next((build / "bucket" / "PL").iterdir())
    perdue.unlink()

    resultat = push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    assert resultat["pushed"] == 1
    assert perdue.exists()


def test_leftovers_of_earlier_builds_are_not_pushed(build):
    """`dist-img/` is never wiped. Only what the site about to be deployed points
    at goes to the bucket, not whatever accumulated next to it."""
    (build / "dist-img" / "PL" / "old.t.12345678.webp").write_bytes(b"x")
    rclone = FakeRclone(build / "bucket")

    push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    assert not (build / "bucket" / "PL" / "old.t.12345678.webp").exists()


def test_a_dry_run_sends_nothing(build):
    rclone = FakeRclone(build / "bucket")

    resultat = push_images(build / "dist", None, REMOTE, dry_run=True, run=rclone, probe=_ok)

    assert resultat["pushed"] == 4
    assert rclone.copies == []


def test_a_truncated_image_is_never_pushed(build):
    """A name is immutable for a year in every cache: a damaged file pushed once
    could not be replaced by any later build. It has to stop before the copy."""
    victime = next((build / "dist-img" / "PL").iterdir())
    victime.write_bytes(b"")
    rclone = FakeRclone(build / "bucket")

    with pytest.raises(SystemExit, match="fingerprint"):
        push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    assert rclone.copies == []


def test_a_missing_local_image_stops_before_the_copy(build):
    next((build / "dist-img" / "PL").iterdir()).unlink()
    rclone = FakeRclone(build / "bucket")

    with pytest.raises(SystemExit, match="absent"):
        push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    assert rclone.copies == []


def test_a_failed_copy_forbids_the_deployment(build):
    rclone = FakeRclone(build / "bucket", copy_code=1)

    with pytest.raises(SystemExit, match="do not deploy"):
        push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)


def test_a_copy_that_claims_success_but_lost_a_file_is_caught(build):
    """The bucket is listed again after the copy: an exit code is not proof."""
    rclone = FakeRclone(build / "bucket", lose=1)

    with pytest.raises(SystemExit, match="still absent"):
        push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)


def test_a_listing_failure_stops_everything(build):
    def rclone(arguments, capture):
        return 1, ""

    with pytest.raises(SystemExit, match="could not list"):
        push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)


def test_a_build_that_serves_its_own_images_has_nothing_to_push(build):
    chemin = build / "dist" / "data" / "manifest.json"
    manifeste = json.loads(chemin.read_text("utf-8"))
    manifeste["image_base"] = "img/"
    chemin.write_text(json.dumps(manifeste), "utf-8")

    with pytest.raises(SystemExit, match="nothing to push"):
        push_images(build / "dist", None, REMOTE, run=FakeRclone(build / "bucket"), probe=_ok)


def test_a_build_without_images_is_refused(build):
    (build / "dist" / "data" / "h" / "c" / "PL.json").write_text(
        json.dumps({"metas": {"pl1": {}}}), "utf-8"
    )

    with pytest.raises(SystemExit, match="no image"):
        push_images(build / "dist", None, REMOTE, run=FakeRclone(build / "bucket"), probe=_ok)


def test_a_public_address_that_does_not_lead_to_the_bucket_forbids_the_deployment(build):
    """The bucket can be complete and every image a 404: a domain attached to
    another bucket, a prefix on one side only. Only a real fetch tells."""
    sondees = []

    def probe(url):
        sondees.append(url)
        return 404, {}

    with pytest.raises(SystemExit, match="404"):
        push_images(build / "dist", None, REMOTE, run=FakeRclone(build / "bucket"), probe=probe)

    assert sondees[0].startswith(BASE + "PL/") and sondees[0].endswith(".webp")


def test_the_public_address_is_checked_even_when_nothing_was_pushed(build):
    rclone = FakeRclone(build / "bucket")
    push_images(build / "dist", None, REMOTE, run=rclone, probe=_ok)

    with pytest.raises(SystemExit, match="404"):
        push_images(build / "dist", None, REMOTE, run=rclone, probe=lambda url: (404, {}))


def test_a_missing_cache_header_is_a_warning_not_a_failure():
    avertissements = public_check(BASE + "PL/x.webp", lambda url: (200, {}))

    assert len(avertissements) == 1 and "Cache-Control" in avertissements[0]


@pytest.mark.parametrize("reponse", [(403, {}), OSError("no network")])
def test_an_inconclusive_public_check_only_warns(reponse):
    """A 403 can be the zone's own bot protection answering a script, and the
    network can be down: neither proves the images are broken."""
    def probe(url):
        if isinstance(reponse, Exception):
            raise reponse
        return reponse

    avertissements = public_check(BASE + "PL/x.webp", probe)

    assert len(avertissements) == 1 and "browser" in avertissements[0]
