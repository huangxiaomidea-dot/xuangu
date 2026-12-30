"""Deploy this release over the matching public base, preserving the host configuration.

Use from an extracted release as the unprivileged service user. All paths relative
to TARGET are fixed. No network requests, privilege changes or service control.
"""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import tempfile

SOURCE = Path(__file__).resolve().parents[1]
# Expected SHA-256 in upstream 558762b. None means a new file.
BASE = {'src/report_history.py': None,
 'src/report_parser.py': None,
 'src/selection_v2.py': None,
 'src/v2_console.py': None,
 'src/zt_v2.py': None,
 'src/fetcher.py': '051717ec603ef78a89f0a737cf61d1ad8ac571548189fca144a6eaf11d0990dd',
 'src/zt_factors.py': '626c9b2f446ca9780b3342cb70892145999013fcdad9ef20b6bf235e66ebe267',
 'src/reporter.py': 'f2556cc8ef4f2b61b146ee77e737eab3f3d2b0bff3b798a80c44177628b7b34e',
 'src/tracker.py': '1928096b8d5326673e2a56f70eab118ace79c685e3e20aa3690d87205752eb10',
 'scripts/run_screen.py': '5facab0047b50a232f18e35b43e8be79ddcfdf3951e5165f6cbee4779f46a262',
 'scripts/run_zt_screen.py': '53e05d19c8f72909e41d8e44397451bbc3b43039e47aa684534b26080b6dac51',
 'templates/index.html': '2fcae6cf9ad90c9cd00a73c33a3c3f96841386704742b7084ad456db87e53ab3',
 'templates/v2.html': None,
 'templates/zt.html': 'b6cd0fd9c5fbd32dfe68c55ff238341cf3c6ce7cf3d183506a4f14063dc03ccf',
 'app.py': 'b70ec91e32ba9f2e0dc0f85bf15b13521f40674a13c57960c198b4bbda025342'}


def digest(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Not a regular file: " + str(path))
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replace(source, dest):
    with tempfile.NamedTemporaryFile(dir=str(dest.parent), delete=False) as out:
        tmp = Path(out.name)
    try:
        shutil.copy2(str(source), str(tmp))
        os.replace(str(tmp), str(dest))
    finally:
        if tmp.exists():
            tmp.unlink()


def restore(target, backup):
    if not (backup / "ready").is_file():
        raise RuntimeError("No complete backup")
    for rel, expected in BASE.items():
        if digest(target / rel) not in (expected, digest(SOURCE / rel)):
            raise RuntimeError("Conflicting local edit: " + rel)
        if digest(backup / rel) != expected:
            raise RuntimeError("Backup mismatch: " + rel)
    for rel, expected in BASE.items():
        dest = target / rel
        if expected:
            replace(backup / rel, dest)
        elif dest.exists():
            dest.unlink()


def deploy(mode, target, backup):
    if target == SOURCE or not (target / "app.py").is_file() or target in backup.parents:
        raise ValueError("Use a separate release tree, site and private backup directory")
    for rel in BASE:
        if (target / rel).parent.resolve() != (target / rel).parent:
            raise ValueError("Unexpected symlink in deployment path")
        if not digest(SOURCE / rel):
            raise RuntimeError("Incomplete release")
    if mode == "restore":
        restore(target, backup)
        return
    mismatch = [r for r in BASE if digest(target / r) != BASE[r]]
    if mismatch:
        raise RuntimeError("Changed files, refusing replacement: " + ", ".join(mismatch))
    if mode == "check":
        print("Base verified:", len(BASE))
        return
    backup.mkdir(mode=0o700)
    for rel in list(BASE) + ["notes/zt_picks.json", "notes/track_record.json"]:
        src = target / rel
        if src.is_file() and not src.is_symlink():
            dst = backup / rel
            dst.parent.mkdir(exist_ok=True)
            shutil.copy2(str(src), str(dst))
    (backup / "ready").touch()
    try:
        for rel, expected in BASE.items():
            if digest(target / rel) != expected:
                raise RuntimeError("Changed during installation: " + rel)
            replace(SOURCE / rel, target / rel)
        if any(digest(target / r) != digest(SOURCE / r) for r in BASE):
            raise RuntimeError("Installed files differ")
    except BaseException:
        restore(target, backup)
        raise
    print("Verified installed files:", len(BASE), "Backup:", backup)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["check", "apply", "restore"])
    p.add_argument("target", type=Path)
    p.add_argument("backup", type=Path)
    args = p.parse_args()
    deploy(args.mode, args.target.resolve(), args.backup.absolute())
