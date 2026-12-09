"""Push the images of a build to the bucket they are served from.

Cloudflare Pages caps a deployment at 20,000 files, and the images are two files
per meta. Built with an absolute `image_base`, the site loads them from an R2
bucket instead, and `cartometa-build` writes them next to `dist/` rather than
inside. This command is the step in between: it copies to the bucket whatever
the build references and the bucket does not hold yet, then checks that nothing
is missing — so that `wrangler pages deploy` is only ever run on a site whose
images are already online.

The transfer itself is rclone's, the tool Cloudflare documents for bulk uploads
to R2: wrangler uploads one object per invocation and cannot list a bucket.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from cartometa.build.assets import content_hash
from cartometa.build.site import IMAGE_BASE, _base_est_absolue, images_dir_for

# The rclone remote and bucket, as `remote:bucket` (or `remote:bucket/prefix`).
# In the environment for the same reason as the image base: it is the same value
# at every publication, and a mistyped one would push to the wrong place.
REMOTE_ENV = "CARTOMETA_IMAGE_REMOTE"

# Same promise as the `/img/*` rule of `_headers`, which no longer applies once
# the images leave Pages: a name carries the fingerprint of its content, so what
# it designates never changes. Stored with the object at upload — R2 replays it
# on every response, and it is what lets Cloudflare's cache answer in place of
# the bucket.
CACHE_CONTROL = "public, max-age=31536000, immutable"

TRANSFERS = 16
# rclone's exit code for "directory not found": what listing a bucket prefix
# that holds nothing yet answers.
RCLONE_NOT_FOUND = 3

# (arguments after `rclone`, capture stdout?) -> (exit code, stdout)
Runner = Callable[[list[str], bool], tuple[int, str]]
# url -> (HTTP status, response headers with lower-case names)
Probe = Callable[[str], tuple[int, dict[str, str]]]


def run_rclone(arguments: list[str], capture: bool) -> tuple[int, str]:
    try:
        resultat = subprocess.run(
            ["rclone", *arguments],
            stdout=subprocess.PIPE if capture else None,
            text=True,
        )
    except FileNotFoundError:
        raise SystemExit(
            "rclone is not installed: it is what copies the images to the bucket.\n"
            "Install it (macOS: brew install rclone - elsewhere: "
            "https://rclone.org/install/), then see \"Images in a bucket\" in the "
            "README for its one-off configuration."
        ) from None
    return resultat.returncode, resultat.stdout or ""


def probe_url(url: str) -> tuple[int, dict[str, str]]:
    requete = urllib.request.Request(
        url, method="HEAD", headers={"User-Agent": "cartometa-push-images"}
    )
    try:
        with urllib.request.urlopen(requete, timeout=20) as reponse:
            return reponse.status, {k.lower(): v for k, v in reponse.headers.items()}
    except urllib.error.HTTPError as erreur:
        return erreur.code, {k.lower(): v for k, v in erreur.headers.items()}


def referenced_images(out_dir: Path) -> tuple[str, list[str]]:
    """The image base of a build and every image name it references, sorted.

    Read from `dist/` itself — the manifest and the country files — and not from
    the content of the images directory: that directory is never wiped, and only
    what the site about to be deployed points at has to be online.
    """
    chemin_manifeste = out_dir / "data" / "manifest.json"
    try:
        manifeste = json.loads(chemin_manifeste.read_text("utf-8"))
    except FileNotFoundError:
        raise SystemExit(
            f"{chemin_manifeste} does not exist: run cartometa-build first."
        ) from None
    noms: set[str] = set()
    for entree in manifeste.get("countries", {}).values():
        pays = json.loads((out_dir / "data" / entree["file"]).read_text("utf-8"))
        for meta in pays.get("metas", {}).values():
            for cle in ("thumb", "full"):
                if meta.get(cle):
                    noms.add(meta[cle])
    return manifeste.get("image_base", IMAGE_BASE), sorted(noms)


def damaged(images_dir: Path, noms: list[str]) -> list[str]:
    """Names whose file is absent, or no longer matches its own fingerprint.

    A name ends in `.<fingerprint>.webp`. Checking it before the upload matters
    more here than anywhere else: an object goes into the bucket under a name
    declared immutable for a year, so a truncated file pushed once would be
    served as-is by every cache, with no later build able to replace it.
    """
    fautifs = []
    for nom in noms:
        chemin = images_dir / nom
        if not chemin.is_file():
            fautifs.append(f"{nom} (absent)")
        elif content_hash(chemin.read_bytes()) != chemin.name.split(".")[-2]:
            fautifs.append(f"{nom} (content does not match its fingerprint)")
    return fautifs


def remote_names(remote: str, run: Runner) -> set[str]:
    code, sortie = run(["lsf", "--files-only", "-R", remote], True)
    if code == RCLONE_NOT_FOUND:
        return set()
    if code != 0:
        raise SystemExit(
            f"rclone could not list {remote} (exit code {code}): nothing was pushed.\n"
            f"Check the remote with: rclone lsd {remote.split(':')[0]}:"
        )
    return {ligne for ligne in sortie.splitlines() if ligne}


def push_images(
    out_dir: Path,
    images_dir: Path | None,
    remote: str,
    dry_run: bool = False,
    run: Runner = run_rclone,
    probe: Probe | None = probe_url,
) -> dict:
    """Bring the bucket up to what `out_dir` references. Safe to re-run.

    Returns the counts; raises SystemExit — before any deployment can follow —
    as soon as one referenced image cannot be vouched for.
    """
    image_base, noms = referenced_images(out_dir)
    if not _base_est_absolue(image_base):
        raise SystemExit(
            f"{out_dir} serves its images itself (image_base is {image_base!r}): "
            f"there is nothing to push.\n"
            f"To move the images to the bucket, build with --image-base, or set "
            f"CARTOMETA_IMAGE_BASE."
        )
    if not noms:
        raise SystemExit(
            f"{out_dir} references no image at all (built with --skip-images?): "
            f"do not deploy it."
        )
    if images_dir is None:
        images_dir = images_dir_for(out_dir, image_base)

    presents = remote_names(remote, run)
    a_pousser = [nom for nom in noms if nom not in presents]
    resultat = {
        "referenced": len(noms), "pushed": len(a_pousser),
        "remote": remote, "image_base": image_base, "warnings": [],
    }

    fautifs = damaged(images_dir, a_pousser)
    if fautifs:
        apercu = "\n".join(f"  - {f}" for f in fautifs[:5])
        raise SystemExit(
            f"{len(fautifs)} image(s) to push are missing or damaged in "
            f"{images_dir}: nothing was pushed.\n{apercu}\n"
            f"Run cartometa-build again - it rewrites them."
        )
    if dry_run:
        return resultat

    if a_pousser:
        with tempfile.TemporaryDirectory() as tampon:
            liste = Path(tampon) / "to-push.txt"
            liste.write_text("\n".join(a_pousser) + "\n", "utf-8")
            code, _ = run([
                "copy", str(images_dir), remote,
                "--files-from", str(liste),
                "--transfers", str(TRANSFERS),
                "--header-upload", f"Cache-Control: {CACHE_CONTROL}",
                "--progress",
            ], False)
        if code != 0:
            raise SystemExit(
                f"rclone stopped with exit code {code}: the bucket is incomplete, "
                f"do not deploy.\n"
                f"Running this command again resumes where it stopped."
            )

        # Listed again rather than trusted: this is the last thing standing
        # between a partial upload and a site published with holes in its gallery.
        manquants = sorted(set(noms) - remote_names(remote, run))
        if manquants:
            apercu = "\n".join(f"  - {m}" for m in manquants[:5])
            raise SystemExit(
                f"{len(manquants)} image(s) are still absent from {remote} after "
                f"the copy: do not deploy.\n{apercu}"
            )

    # Even when nothing had to be pushed: the bucket being complete does not make
    # the address right, and that address may be what changed since last time.
    if probe is not None:
        resultat["warnings"] = public_check(image_base + (a_pousser or noms)[0], probe)
    return resultat


def public_check(url: str, probe: Probe) -> list[str]:
    """Fetch one freshly pushed image the way a visitor will.

    The listing proves the objects are in the bucket; it says nothing of the
    address the site was built with. A domain attached to another bucket, or a
    prefix present on one side only, would leave every image a 404 behind a
    perfectly complete bucket.
    """
    try:
        statut, entetes = probe(url)
    except OSError as erreur:
        return [f"could not reach {url} ({erreur}): open it in a browser before "
                f"deploying."]
    if statut == 404:
        raise SystemExit(
            f"{url} answers 404 although the image is in the bucket: the image "
            f"base of this build does not lead to that bucket. Do not deploy.\n"
            f"Check the custom domain of the bucket, and that --image-base and "
            f"the remote name the same place (same prefix, if any)."
        )
    if statut != 200:
        return [f"{url} answers {statut}: open it in a browser before deploying."]
    if "immutable" not in entetes.get("cache-control", ""):
        return [
            f"{url} is served without the expected Cache-Control "
            f"({entetes.get('cache-control') or 'none'}): the images work, but "
            f"every view will be billed as a read of the bucket instead of being "
            f"answered by the cache."
        ]
    return []


def main() -> None:
    analyseur = argparse.ArgumentParser(
        description="Pushes the images of a build to the bucket they are served from"
    )
    analyseur.add_argument("--out", type=Path, default=Path("dist"),
                           help="The build to publish. Default: dist")
    analyseur.add_argument(
        "--images", type=Path, default=None,
        help="Where the build wrote its images. Default: <out>-img/",
    )
    analyseur.add_argument(
        "--remote", default=os.environ.get(REMOTE_ENV, ""),
        help=(
            "rclone destination, as remote:bucket (e.g. r2:cartometa-img). "
            f"Failing the option, the {REMOTE_ENV} environment variable is read."
        ),
    )
    analyseur.add_argument(
        "--dry-run", action="store_true",
        help="Only reports how many images the bucket is missing.",
    )
    arguments = analyseur.parse_args()
    if not arguments.remote:
        raise SystemExit(
            f"No destination: pass --remote remote:bucket, or set {REMOTE_ENV} "
            f"once and for all in the environment."
        )

    resultat = push_images(
        arguments.out, arguments.images, arguments.remote, arguments.dry_run
    )

    deja = resultat["referenced"] - resultat["pushed"]
    if arguments.dry_run:
        print(f"{resultat['pushed']} image(s) to push to {resultat['remote']}, "
              f"{deja} already there. Nothing was sent (--dry-run).")
        return
    print(f"{resultat['pushed']} image(s) pushed to {resultat['remote']}, "
          f"{deja} already there: all {resultat['referenced']} images of "
          f"{arguments.out} are online.")
    for avertissement in resultat["warnings"]:
        print(f"\nWarning: {avertissement}")
    if resultat["warnings"]:
        print(f"\nSettle the warning above before deploying {arguments.out}.")
    else:
        print(f"\n{arguments.out} can be deployed.")


if __name__ == "__main__":
    main()
