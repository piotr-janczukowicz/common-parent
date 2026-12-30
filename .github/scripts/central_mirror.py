"""Plans, checks and assembles one Maven Central deployment for the repositories in central-mirror.json.

Subcommands:
  plan       newest tag, or the version an entry names, per repository, Central presence per artifact, dependency pre-check; writes plan.json and
             sets the step output needed=true|false
  checkouts  prints "<owner/repo> <tag> <dir>" per repository to build
  builds     prints "<dir> <version> <syncBuildConfig>" per repository to build, in order
  assemble   merges the per-repository bundles, keeps only the artifacts Central lacks, validates, writes one zip
  name       prints the upload query string (deployment name and publishing type)
  record     writes the deployment record that later plan runs read
  probe      read-only calls to the Portal "published" endpoint; prints the status and body of each answer
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from pathlib import Path

TAG = re.compile(r"^v(\d+(?:\.\d+)*)$")
POM_NS = "http://maven.apache.org/POM/4.0.0"
NS = {"m": POM_NS}
REPO1 = "https://repo1.maven.org/maven2"
PORTAL = "https://central.sonatype.com/api/v1/publisher"
PUBLISHING_TYPES = ("USER_MANAGED", "AUTOMATIC")
OPTIONAL_CHECKSUMS = (".sha256", ".sha512")  # Central requires only .md5 and .sha1, and its monthly limit counts every file
CHECKSUMS = (".md5", ".sha1", *OPTIONAL_CHECKSUMS)


def fail(msg):
    print(f"::error::{msg}")
    sys.exit(1)


def http(url, method="GET", token=None, accept=None):
    """Returns (status, body); retries transport errors and 5xx answers twice."""
    req = urllib.request.Request(url, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if accept:
        req.add_header("Accept", accept)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 2:
                return e.code, e.read()
        except urllib.error.URLError as e:
            if attempt == 2:
                fail(f"{method} {url}: {e.reason}")
        time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def gh(path, accept="application/vnd.github+json"):
    """GET from the GitHub API; every status other than 200 is an error, never an empty result."""
    status, body = http(f"https://api.github.com/{path}", token=os.environ.get("GH_TOKEN"), accept=accept)
    if status != 200:
        fail(f"GitHub API {path}: HTTP {status}")
    return body


def newest_tag(repo):
    """Returns (tag, version) of the highest v<version> tag by numeric order, or (None, None) without one."""
    tags, page = [], 1
    while True:
        refs = json.loads(gh(f"repos/{repo}/git/matching-refs/tags/v?per_page=100&page={page}"))
        tags += [r["ref"].removeprefix("refs/tags/") for r in refs]
        if len(refs) < 100:
            break
        page += 1
    versions = [(tuple(int(p) for p in m.group(1).split(".")), t, m.group(1)) for t in tags if (m := TAG.match(t))]
    return max(versions)[1:] if versions else (None, None)


def tag_of(entry):
    """Returns (tag, version) an entry stands for: the version it names, else the newest tag of its repository."""
    version = entry.get("version")
    return (f"v{version}", version) if version else newest_tag(entry["repo"])


def on_central(group, artifact, version):
    """True if repo1 serves the POM; False on 404; any other status stops the run."""
    url = f"{REPO1}/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom"
    status, _ = http(url, method="HEAD")
    if status == 200:
        return True
    if status == 404:
        return False
    fail(f"Maven Central answered HTTP {status} for {url}")


def parse_xml(raw):
    """Parses a POM given as UTF-8 bytes or text. A document type or entity declaration is refused: a POM has none,
    and entity expansion is how an XML document turns hostile."""
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    try:
        declarations = data.decode("utf-8")
    except UnicodeDecodeError:
        fail("a POM is not UTF-8")
    if "<!DOCTYPE" in declarations or "<!ENTITY" in declarations:
        fail("a POM declares a document type or an entity")
    return ET.fromstring(data)


def pom_at(repo, tag, path="pom.xml"):
    raw = gh(f"repos/{repo}/contents/{urllib.parse.quote(path)}?ref={tag}", accept="application/vnd.github.raw")
    return parse_xml(raw)


def text(el, name):
    child = el.find(f"m:{name}", NS)
    return child.text.strip() if child is not None and child.text else None


def own_dependencies(pom, group, load_module, base="", inherited=None):
    """Yields (artifactId, version, where) for the parent and every dependency of the group, modules included.

    load_module(path) returns the POM at a path relative to the repository root. Versions are resolved against the
    POM's own properties; an unresolvable one stays as written, with its ${...} placeholder."""
    props = dict(inherited or {})
    props["project.groupId"] = group
    for p in pom.findall("m:properties/*", NS):
        props[p.tag.split("}")[1]] = (p.text or "").strip()
    props["project.version"] = text(pom, "version") or ""
    where = f"{base}pom.xml"

    def resolve(v):
        return re.sub(r"\$\{([^}]+)\}", lambda m: props.get(m.group(1), m.group(0)), v or "")

    parent = pom.find("m:parent", NS)
    if parent is not None and resolve(text(parent, "groupId")) == group:
        yield text(parent, "artifactId"), text(parent, "version"), f"{where} <parent>"
    for dep in pom.iter(f"{{{POM_NS}}}dependency"):
        if resolve(text(dep, "groupId")) == group and text(dep, "version"):
            yield text(dep, "artifactId"), resolve(text(dep, "version")), f"{where} dependency"
    for mod in pom.findall("m:modules/m:module", NS):
        sub = f"{base}{mod.text.strip()}/"
        yield from own_dependencies(load_module(f"{sub}pom.xml"), group, load_module, sub, props)


def plan_repos(cfg):
    """Returns (entries, errors): one entry per listed repository that has a tag, in list order. A repository can be
    listed more than once, for several versions."""
    group, entries, errors, built = cfg["groupId"], [], [], {}
    repos = cfg["repos"]
    for index, entry in enumerate(repos):
        repo = entry["repo"]
        tag, version = tag_of(entry)
        if tag is None:
            print(f"::notice::{repo} has no v<version> tag yet; skipped")
            continue
        missing = [art for art in entry["artifacts"] if not on_central(group, art, version)]
        root = pom_at(repo, tag)
        pom_version = text(root, "version")
        if pom_version not in (version, f"{version}-SNAPSHOT"):
            errors.append(f"{repo} {tag}: pom version {pom_version} does not match the tag")
        for art, ver, where in own_dependencies(root, group, lambda p, r=repo, t=tag: pom_at(r, t, p)):
            if art in entry["artifacts"] or ver in built.get(art, ()):
                continue
            if "${" in (ver or ""):
                errors.append(f"{repo} {tag}: cannot resolve the version of {art} ({where}: {ver})")
            elif not on_central(group, art, ver):
                later = any(art in e["artifacts"] for e in repos[index + 1 :])
                errors.append(
                    f"{repo} {tag} needs {group}:{art}:{ver} ({where}), which is neither on Maven Central "
                    "nor built earlier in this run" + (" (it is listed later: fix the order)" if later else "")
                )
        for art in entry["artifacts"]:
            built.setdefault(art, set()).add(version)
        entries.append(
            {
                "repo": repo,
                "tag": tag,
                "version": version,
                "artifacts": entry["artifacts"],
                "missing": missing,
                "syncBuildConfig": entry.get("syncBuildConfig", False),
                "dir": f"{repo.split('/')[1]}-{version}",
            }
        )
    return entries, errors


def is_pending(last, fingerprint):
    """True when the last uploaded deployment holds exactly the missing set and did not fail."""
    return last.get("fingerprint") == fingerprint and last.get("state") != "FAILED"


def write_step_summary(entries):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    summary = ["| Repository | Tag | Missing on Central |", "|---|---|---|"]
    for r in entries:
        summary.append(f"| {r['repo']} | {r['tag']} | {', '.join(r['missing']) or 'none'} |")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(summary) + "\n")


def already_pending(a, fingerprint):
    """True, after saying so, when the last deployment holds exactly these components and is not to be ignored."""
    if a.ignore_pending == "true" or not a.last or not Path(a.last).is_file():
        return False
    last = json.loads(Path(a.last).read_text())
    if not is_pending(last, fingerprint):
        return False
    print(
        f"::notice::Deployment {last.get('id')} ({last.get('created')}, {last.get('state')}) already holds "
        "exactly these components; publish or drop it in the Portal, or run by hand with ignore_pending"
    )
    return True


def set_output(name, value):
    line = f"{name}={value}"
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(line + "\n")
    else:
        print(line)


def cmd_plan(a):
    cfg = json.loads(Path(a.config).read_text())
    group = cfg["groupId"]
    entries, errors = plan_repos(cfg)
    missing = sorted(f"{group}:{art}:{r['version']}" for r in entries for art in r["missing"])
    fingerprint = hashlib.sha256("\n".join(missing).encode()).hexdigest()
    for line in missing:
        print(f"Missing on Central: {line}")
    if not missing and not errors:
        print("Nothing is missing on Maven Central.")
    write_step_summary(entries)
    if errors:
        for e in errors:
            print(f"::error::{e}")
        sys.exit(1)
    needed = bool(missing) and not already_pending(a, fingerprint)
    Path(a.out).write_text(
        json.dumps({"groupId": group, "repos": entries, "missing": missing, "fingerprint": fingerprint}, indent=2)
    )
    set_output("needed", "true" if needed else "false")


def cmd_checkouts(a):
    for r in json.loads(Path(a.plan).read_text())["repos"]:
        print(r["repo"], r["tag"], r["dir"])


def cmd_builds(a):
    for r in json.loads(Path(a.plan).read_text())["repos"]:
        print(r["dir"], r["version"], "true" if r["syncBuildConfig"] else "false")


def gav_of(name, depth):
    """(artifactId, version) of a bundle entry below a group path of `depth` segments, or None."""
    parts = name.split("/")
    return (parts[depth], parts[depth + 1]) if len(parts) > depth + 2 else None


def safe_name(name):
    parts = name.split("/")
    return not name.startswith("/") and ".." not in parts and "\\" not in name


def stage_bundle(r, src, group_path, want, stage):
    """Extracts the wanted components of the one central bundle of repository entry r into stage, without the optional
    checksums."""
    depth = len(group_path.split("/"))
    zips = list((Path(src) / r["dir"]).glob("**/target/central-publishing/*.zip"))
    if len(zips) != 1:
        fail(f"{r['repo']}: expected one central bundle, found {len(zips)}")
    with zipfile.ZipFile(zips[0]) as z:
        files = [n for n in z.namelist() if not n.endswith("/")]
        if any(not safe_name(n) or not n.startswith(group_path + "/") for n in files):
            fail(f"{r['repo']}: the bundle holds files outside {group_path}")
        staged = {n.split("/")[depth] for n in files}
        if set(r["artifacts"]) != staged:
            fail(f"{r['repo']}: bundle holds {sorted(staged)}, central-mirror.json lists {sorted(r['artifacts'])}")
        for n in files:
            if gav_of(n, depth) in want and not n.endswith(OPTIONAL_CHECKSUMS):
                z.extract(n, stage)


def cmd_assemble(a):
    plan = json.loads(Path(a.plan).read_text())
    group_path = plan["groupId"].replace(".", "/")
    want = {(art, r["version"]) for r in plan["repos"] for art in r["missing"]}
    stage = Path(tempfile.mkdtemp())
    for r in plan["repos"]:
        stage_bundle(r, a.src, group_path, want, stage)
    validate(stage, group_path, want)
    files = sorted(f for f in stage.rglob("*") if f.is_file())
    with zipfile.ZipFile(a.out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(f, f.relative_to(stage).as_posix())
    print(f"Bundle {a.out}: {len(want)} components, {len(files)} files")


def check_files(art, ver, files):
    """Fails unless the POM, a signature and checksums for every file, and sources and javadoc next to a main jar
    are among the file names of a component directory."""
    if f"{art}-{ver}.pom" not in files:
        fail(f"{art}:{ver} has no POM")
    for f in sorted(files):
        if f.endswith((".asc",) + CHECKSUMS):
            continue
        for ext in (".asc", ".md5", ".sha1"):
            if f + ext not in files:
                fail(f"{art}:{ver}: {f} has no {ext}")
    if f"{art}-{ver}.jar" in files:
        for c in ("sources", "javadoc"):
            if f"{art}-{ver}-{c}.jar" not in files:
                fail(f"{art}:{ver} has no {c} jar")


def check_component(stage, group_path, art, ver):
    d = stage / group_path / art / ver
    if not d.is_dir():
        fail(f"{art}:{ver} is missing from the staged artifacts")
    if ver.endswith("-SNAPSHOT"):
        fail(f"{art}:{ver} is a SNAPSHOT")
    check_files(art, ver, {f.name for f in d.iterdir()})
    pom_file = d / f"{art}-{ver}.pom"
    if "-SNAPSHOT" in pom_file.read_text(encoding="utf-8"):
        fail(f"{art}:{ver}: the POM mentions a SNAPSHOT")
    pom_version = text(parse_xml(pom_file.read_bytes()), "version")
    if pom_version not in (ver, None):
        fail(f"{art}:{ver}: the POM says version {pom_version}")


def validate(stage, group_path, want):
    """Fails unless every wanted component is present, release-versioned, signed and checksummed, with sources and
    javadoc next to a main jar, and nothing else is staged."""
    for art, ver in sorted(want):
        check_component(stage, group_path, art, ver)
    extra = {(p.parent.parent.name, p.parent.name) for p in stage.rglob("*.pom")} - want
    if extra:
        fail(f"unexpected components staged: {sorted(extra)}")


def cmd_name(a):
    print(urllib.parse.urlencode({"name": "Deployment", "publishingType": a.type}))


def cmd_record(a):
    plan = json.loads(Path(a.plan).read_text())
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(
        json.dumps(
            {
                "id": a.id,
                "type": a.type,
                "state": a.state,
                "fingerprint": plan["fingerprint"],
                "missing": plan["missing"],
                "created": datetime.now(UTC).isoformat(),
            },
            indent=2,
        )
    )


def cmd_probe(a):
    """Prints the answer of GET /published for each component. Diagnostic: always exits 0."""
    plan = json.loads(Path(a.plan).read_text())
    user, password = os.environ.get("CENTRAL_USERNAME", ""), os.environ.get("CENTRAL_PASSWORD", "")
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    print(f"::add-mask::{token}")  # derived from two secrets, so the runner does not know it as one
    components = list(a.component)
    if plan["missing"]:
        components.append(plan["missing"][0].split(":", 1)[1])
    for comp in components:
        art, ver = comp.split(":")
        query = urllib.parse.urlencode({"namespace": plan["groupId"], "name": art, "version": ver})
        status, body = http(f"{PORTAL}/published?{query}", token=token)
        print(f"{art}:{ver} -> HTTP {status} {body.decode('utf-8', 'replace')[:300]}")


COMMANDS = {
    "plan": cmd_plan,
    "checkouts": cmd_checkouts,
    "builds": cmd_builds,
    "assemble": cmd_assemble,
    "name": cmd_name,
    "record": cmd_record,
    "probe": cmd_probe,
}


def main(argv=None):
    p = argparse.ArgumentParser()
    s = p.add_subparsers(dest="cmd", required=True)
    x = s.add_parser("plan")
    x.add_argument("--config", required=True)
    x.add_argument("--last")
    x.add_argument("--ignore-pending", default="false")
    x.add_argument("--out", required=True)
    for n in ("checkouts", "builds"):
        s.add_parser(n).add_argument("--plan", required=True)
    x = s.add_parser("name")
    x.add_argument("--type", required=True, choices=PUBLISHING_TYPES)
    x = s.add_parser("assemble")
    x.add_argument("--plan", required=True)
    x.add_argument("--src", required=True)
    x.add_argument("--out", required=True)
    x = s.add_parser("record")
    x.add_argument("--plan", required=True)
    x.add_argument("--id", required=True)
    x.add_argument("--type", required=True, choices=PUBLISHING_TYPES)
    x.add_argument("--state", required=True)
    x.add_argument("--out", required=True)
    x = s.add_parser("probe")
    x.add_argument("--plan", required=True)
    x.add_argument("--component", action="append", default=[], help="artifactId:version expected to be published")
    a = p.parse_args(argv)
    COMMANDS[a.cmd](a)


if __name__ == "__main__":
    main()
