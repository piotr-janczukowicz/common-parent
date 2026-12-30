import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import central_mirror as cm

GROUP = "io.github.acme"
GP = "io/github/acme"


def pom(version, parent=None, deps=(), props=None, modules=()):
    ns = 'xmlns="http://maven.apache.org/POM/4.0.0"'
    parts = [f"<project {ns}>"]
    if parent:
        parts.append(f"<parent><groupId>{GROUP}</groupId><artifactId>{parent[0]}</artifactId><version>{parent[1]}</version></parent>")
    if version:
        parts.append(f"<version>{version}</version>")
    if props:
        parts.append("<properties>" + "".join(f"<{k}>{v}</{k}>" for k, v in props.items()) + "</properties>")
    if deps:
        parts.append("<dependencies>" + "".join(
            f"<dependency><groupId>{GROUP}</groupId><artifactId>{a}</artifactId><version>{v}</version></dependency>"
            for a, v in deps) + "</dependencies>")
    if modules:
        parts.append("<modules>" + "".join(f"<module>{m}</module>" for m in modules) + "</modules>")
    parts.append("</project>")
    return cm.parse_xml("".join(parts))


class FakeWorld:
    """Tags per repo, poms per (repo, path), or (repo, path, tag) for one tag, and the (artifact, version)s on Central."""

    def __init__(self, tags, poms, central):
        self.tags, self.poms, self.central = tags, poms, set(central)

    def patches(self):
        return [
            mock.patch.object(cm, "newest_tag", lambda repo: self.tags[repo]),
            mock.patch.object(cm, "pom_at", lambda repo, tag, path="pom.xml":
                              self.poms.get((repo, path, tag), self.poms[(repo, path)])),
            mock.patch.object(cm, "on_central", lambda g, a, v: (a, v) in self.central),
        ]


def run_plan(world, cfg, last=None, ignore="false"):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "cfg.json").write_text(json.dumps(cfg))
    out = tmp / "out"
    if last is not None:
        (tmp / "last.json").write_text(json.dumps(last))
    args = ["plan", "--config", str(tmp / "cfg.json"), "--out", str(tmp / "plan.json"), "--ignore-pending", ignore]
    if last is not None:
        args += ["--last", str(tmp / "last.json")]
    env = {"GITHUB_OUTPUT": str(out)}
    ps = world.patches()
    for p in ps:
        p.start()
    try:
        with mock.patch.dict(os.environ, env, clear=False):
            code = 0
            try:
                cm.main(args)
            except SystemExit as e:
                code = e.code
    finally:
        mock.patch.stopall()
    needed = None
    if out.exists():
        needed = out.read_text().strip().split("=")[1]
    plan = json.loads((tmp / "plan.json").read_text()) if (tmp / "plan.json").exists() else None
    return code, needed, plan


CFG = {"groupId": GROUP, "repos": [
    {"repo": "o/parent", "artifacts": ["parent"]},
    {"repo": "o/core", "artifacts": ["core"]},
]}


def base_world(central=(), core_dep="2", tags=None):
    return FakeWorld(
        tags or {"o/parent": ("v2", "2"), "o/core": ("v3", "3")},
        {("o/parent", "pom.xml"): pom("2-SNAPSHOT"),
         ("o/core", "pom.xml"): pom("3-SNAPSHOT", parent=("parent", core_dep))},
        central,
    )


class TagTest(unittest.TestCase):
    def test_numeric_order_not_lexical(self):
        refs = [{"ref": f"refs/tags/{t}"} for t in ["v1", "v10", "v11", "v2", "v9", "latest"]]
        with mock.patch.object(cm, "gh", lambda p: json.dumps(refs)):
            self.assertEqual(("v11", "11"), cm.newest_tag("o/x"))

    def test_dotted_versions(self):
        refs = [{"ref": f"refs/tags/{t}"} for t in ["v2026.3.10.7", "v2026.3.10.10", "v2026.3.10.9"]]
        with mock.patch.object(cm, "gh", lambda p: json.dumps(refs)):
            self.assertEqual(("v2026.3.10.10", "2026.3.10.10"), cm.newest_tag("o/x"))

    def test_no_tags(self):
        with mock.patch.object(cm, "gh", lambda p: "[]"):
            self.assertEqual((None, None), cm.newest_tag("o/x"))


class PlanTest(unittest.TestCase):
    def test_everything_missing(self):
        code, needed, plan = run_plan(base_world(), CFG)
        self.assertEqual((0, "true"), (code, needed))
        self.assertEqual([f"{GROUP}:core:3", f"{GROUP}:parent:2"], plan["missing"])

    def test_nothing_missing(self):
        code, needed, _ = run_plan(base_world(central={("parent", "2"), ("core", "3")}), CFG)
        self.assertEqual((0, "false"), (code, needed))

    def test_dependency_built_earlier_is_fine(self):
        code, _, _ = run_plan(base_world(), CFG)
        self.assertEqual(0, code)

    def test_unknown_dependency_fails(self):
        code, needed, _ = run_plan(base_world(core_dep="1"), CFG)
        self.assertEqual(1, code)
        self.assertIsNone(needed)

    def test_an_entry_can_name_an_older_version(self):
        world = base_world(core_dep="1")
        world.poms[("o/parent", "pom.xml", "v1")] = pom("1-SNAPSHOT")
        cfg = {"groupId": GROUP, "repos": [{**CFG["repos"][0], "version": "1"}, *CFG["repos"]]}
        code, needed, plan = run_plan(world, cfg)
        self.assertEqual((0, "true"), (code, needed))
        self.assertEqual([f"{GROUP}:core:3", f"{GROUP}:parent:1", f"{GROUP}:parent:2"], plan["missing"])
        self.assertEqual("v1", plan["repos"][0]["tag"])
        self.assertEqual(3, len({r["dir"] for r in plan["repos"]}))

    def test_dependency_on_central_is_fine(self):
        code, _, _ = run_plan(base_world(core_dep="1", central={("parent", "1")}), CFG)
        self.assertEqual(0, code)

    def test_dependency_listed_later_fails(self):
        cfg = {"groupId": GROUP, "repos": list(reversed(CFG["repos"]))}
        code, _, _ = run_plan(base_world(), cfg)
        self.assertEqual(1, code)

    def test_pom_version_mismatch_fails(self):
        w = base_world()
        w.poms[("o/parent", "pom.xml")] = pom("5-SNAPSHOT")
        self.assertEqual(1, run_plan(w, CFG)[0])

    def test_release_version_in_pom_is_accepted(self):
        w = base_world()
        w.poms[("o/parent", "pom.xml")] = pom("2")
        self.assertEqual(0, run_plan(w, CFG)[0])

    def test_repo_without_tag_is_skipped(self):
        w = base_world(tags={"o/parent": (None, None), "o/core": ("v3", "3")}, core_dep="1", central={("parent", "1")})
        code, _, plan = run_plan(w, CFG)
        self.assertEqual(0, code)
        self.assertEqual(["o/core"], [r["repo"] for r in plan["repos"]])

    def test_property_version_and_modules(self):
        w = base_world(central={("parent", "2"), ("core", "3")})
        w.poms[("o/core", "pom.xml")] = pom("3-SNAPSHOT", props={"parent.version": "7"}, modules=["sub"])
        w.poms[("o/core", "sub/pom.xml")] = pom(None, deps=[("parent", "${parent.version}")])
        code, _, _ = run_plan(w, CFG)
        self.assertEqual(1, code)  # parent 7 is neither on Central nor built

    def test_unresolvable_property_fails(self):
        w = base_world()
        w.poms[("o/core", "pom.xml")] = pom("3-SNAPSHOT", deps=[("parent", "${nope}")])
        self.assertEqual(1, run_plan(w, CFG)[0])

    def test_pending_deployment_skips(self):
        fp = run_plan(base_world(), CFG)[2]["fingerprint"]
        last = {"id": "d1", "state": "VALIDATED", "fingerprint": fp, "created": "x"}
        self.assertEqual((0, "false"), run_plan(base_world(), CFG, last=last)[:2])

    def test_failed_pending_deployment_uploads_again(self):
        fp = run_plan(base_world(), CFG)[2]["fingerprint"]
        last = {"id": "d1", "state": "FAILED", "fingerprint": fp}
        self.assertEqual((0, "true"), run_plan(base_world(), CFG, last=last)[:2])

    def test_ignore_pending(self):
        fp = run_plan(base_world(), CFG)[2]["fingerprint"]
        last = {"id": "d1", "state": "VALIDATED", "fingerprint": fp}
        self.assertEqual((0, "true"), run_plan(base_world(), CFG, last=last, ignore="true")[:2])

    def test_different_missing_set_uploads(self):
        last = {"id": "d1", "state": "VALIDATED", "fingerprint": "other"}
        self.assertEqual((0, "true"), run_plan(base_world(), CFG, last=last)[:2])


class CentralTest(unittest.TestCase):
    def test_statuses(self):
        for status, expected in ((200, True), (404, False)):
            with mock.patch.object(cm, "http", lambda *a, status=status, **k: (status, b"")):
                self.assertEqual(expected, cm.on_central(GROUP, "a", "1"))

    def test_other_status_stops(self):
        with mock.patch.object(cm, "http", lambda *a, **k: (503, b"")), self.assertRaises(SystemExit):
            cm.on_central(GROUP, "a", "1")

    def test_github_error_stops(self):
        with mock.patch.object(cm, "http", lambda *a, **k: (404, b"")), self.assertRaises(SystemExit):
            cm.gh("repos/o/x/git/matching-refs/tags/v")


def make_bundle(path, files):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)


def component(art, ver, jar=True, asc=True, sources=True, javadoc=True, pom_text=None):
    d = f"{GP}/{art}/{ver}/"
    names = [f"{art}-{ver}.pom"]
    if jar:
        names.append(f"{art}-{ver}.jar")
        if sources:
            names.append(f"{art}-{ver}-sources.jar")
        if javadoc:
            names.append(f"{art}-{ver}-javadoc.jar")
    files = {}
    for n in names:
        files[d + n] = pom_text or f"<project xmlns=\"http://maven.apache.org/POM/4.0.0\"><version>{ver}</version></project>" if n.endswith(".pom") else "x"
        for ext in ((".asc",) if asc else ()) + (".md5", ".sha1"):
            files[d + n + ext] = "c"
    return files


class AssembleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.plan = {"groupId": GROUP, "missing": [], "fingerprint": "f", "repos": [
            {"repo": "o/a", "dir": "a", "version": "2", "artifacts": ["a", "b"], "missing": ["a"], "syncBuildConfig": False}]}
        (self.tmp / "plan.json").write_text(json.dumps(self.plan))

    def assemble(self, files):
        target = self.tmp / "src/a/target/central-publishing"
        target.mkdir(parents=True, exist_ok=True)
        make_bundle(target / "central-bundle.zip", files)
        out = self.tmp / "out.zip"
        cm.main(["assemble", "--plan", str(self.tmp / "plan.json"), "--src", str(self.tmp / "src"), "--out", str(out)])
        return out

    def test_keeps_only_missing_components(self):
        files = {**component("a", "2"), **component("b", "2")}
        out = self.assemble(files)
        with zipfile.ZipFile(out) as z:
            self.assertTrue(all(f"{GP}/a/2/" in n for n in z.namelist()))
            self.assertIn(f"{GP}/a/2/a-2.jar.asc", z.namelist())

    def test_leaves_out_the_optional_checksums(self):
        files = {**component("a", "2"), **component("b", "2")}
        required = {n for n in files if f"{GP}/a/2/" in n}
        optional = {n + ext: "x" for n in files if not n.endswith((".asc", ".md5", ".sha1")) for ext in (".sha256", ".sha512")}
        with zipfile.ZipFile(self.assemble({**files, **optional})) as z:
            self.assertEqual(required, set(z.namelist()))

    def test_unlisted_module_fails(self):
        with self.assertRaises(SystemExit):
            self.assemble({**component("a", "2"), **component("b", "2"), **component("c", "2")})

    def test_missing_module_fails(self):
        with self.assertRaises(SystemExit):
            self.assemble(component("a", "2"))

    def test_file_without_signature_fails(self):
        with self.assertRaises(SystemExit):
            self.assemble({**component("a", "2", asc=False), **component("b", "2")})

    def test_missing_javadoc_fails(self):
        with self.assertRaises(SystemExit):
            self.assemble({**component("a", "2", javadoc=False), **component("b", "2")})

    def test_snapshot_pom_fails(self):
        bad = component("a", "2", pom_text="<project xmlns=\"http://maven.apache.org/POM/4.0.0\"><version>2</version><x>1-SNAPSHOT</x></project>")
        with self.assertRaises(SystemExit):
            self.assemble({**bad, **component("b", "2")})

    def test_pom_packaging_needs_no_jars(self):
        self.assemble({**component("a", "2", jar=False), **component("b", "2")})

    def test_zero_bundles_fails(self):
        with self.assertRaises(SystemExit):
            cm.main(["assemble", "--plan", str(self.tmp / "plan.json"), "--src", str(self.tmp), "--out", str(self.tmp / "o.zip")])

    def test_path_escape_fails(self):
        with self.assertRaises(SystemExit):
            self.assemble({**component("a", "2"), **component("b", "2"), f"{GP}/../evil": "x"})

    def test_pom_with_a_document_type_fails(self):
        bad = component("a", "2", pom_text=HOSTILE_POM)
        with self.assertRaises(SystemExit):
            self.assemble({**bad, **component("b", "2")})


POM_2 = '<project xmlns="http://maven.apache.org/POM/4.0.0"><version>2</version></project>'
HOSTILE_POM = (
    '<!DOCTYPE project [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>'
    '<project xmlns="http://maven.apache.org/POM/4.0.0"><version>2</version><x>&lol2;</x></project>'
)


class XmlTest(unittest.TestCase):
    def test_text_and_bytes_are_parsed(self):
        self.assertEqual("2", cm.text(cm.parse_xml(POM_2), "version"))
        self.assertEqual("2", cm.text(cm.parse_xml(POM_2.encode("utf-8")), "version"))

    def test_document_type_is_refused(self):
        with self.assertRaises(SystemExit):
            cm.parse_xml(HOSTILE_POM)

    def test_entity_declaration_is_refused(self):
        with self.assertRaises(SystemExit):
            cm.parse_xml('<!ENTITY x "1"><project xmlns="http://maven.apache.org/POM/4.0.0"/>')

    def test_other_encoding_is_refused(self):
        with self.assertRaises(SystemExit):
            cm.parse_xml(POM_2.encode("utf-16"))


class ProbeTest(unittest.TestCase):
    def test_masks_the_derived_token_before_any_call(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "plan.json").write_text(json.dumps({"groupId": GROUP, "missing": [], "repos": []}))
        calls = []
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"CENTRAL_USERNAME": "u", "CENTRAL_PASSWORD": "p"}),
            mock.patch.object(cm, "http", lambda url, method="GET", token=None, accept=None: calls.append(token) or (200, b"{}")),
            mock.patch("sys.stdout", buf),
        ):
            cm.main(["probe", "--plan", str(tmp / "plan.json"), "--component", "a:2"])
        self.assertEqual(["dTpw"], calls)
        self.assertEqual("::add-mask::dTpw", buf.getvalue().splitlines()[0])


class CommandTest(unittest.TestCase):
    def test_every_subcommand_is_registered(self):
        self.assertEqual({"plan", "checkouts", "builds", "assemble", "name", "record", "probe"}, set(cm.COMMANDS))


class OutputTest(unittest.TestCase):
    def test_name_and_record(self):
        tmp = Path(tempfile.mkdtemp())
        plan = {"groupId": GROUP, "missing": [f"{GROUP}:a:2"], "fingerprint": "f",
                "repos": [{"dir": "a", "repo": "o/a", "tag": "v2", "version": "2", "missing": ["a"], "syncBuildConfig": True}]}
        (tmp / "plan.json").write_text(json.dumps(plan))
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            cm.main(["name", "--type", "USER_MANAGED"])
            cm.main(["builds", "--plan", str(tmp / "plan.json")])
            cm.main(["checkouts", "--plan", str(tmp / "plan.json")])
        self.assertEqual(["name=Deployment&publishingType=USER_MANAGED", "a 2 true", "o/a v2 a"], buf.getvalue().split("\n")[:3])
        cm.main(["record", "--plan", str(tmp / "plan.json"), "--id", "d", "--type", "AUTOMATIC", "--state", "VALIDATED",
                 "--out", str(tmp / "r/deployment.json")])
        rec = json.loads((tmp / "r/deployment.json").read_text())
        self.assertEqual(("d", "AUTOMATIC", "f"), (rec["id"], rec["type"], rec["fingerprint"]))

    def test_unknown_publishing_type_is_refused(self):
        with self.assertRaises(SystemExit):
            cm.main(["name", "--plan", "x", "--type", "MANUAL"])


if __name__ == "__main__":
    unittest.main()
